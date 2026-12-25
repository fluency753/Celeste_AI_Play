import asyncio
import json
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib.request import Request, urlopen

from calibration.isolation import generated_dirs_fixture
from orchestrator.launch_options import build
from orchestrator.map_task import Map, MapTask, validate_task
from orchestrator.run import parse_args
from orchestrator.session_store import load_json, write_json


setUpModule, tearDownModule = generated_dirs_fixture()


def identity(sid, mode=0):
    return {'sid': sid, 'mode': mode}


LOBBY = identity('Collab/0-Lobbies/1')
OTHER_LOBBY = identity('Collab/0-Lobbies/2')
MAP_A = identity('Collab/1/Map')
MAP_B = identity('Collab/1/Map', 1)
SIDE = identity('Collab/1/Other')
HEART = identity('Collab/1/Heart')
OTHER = identity('Collab/2/Map')
START = identity('0-Lobby/TempleTrials')
GATEWAY = identity('Ascensia/manyMaps/Gateway')
POND = identity('Ascensia/manyMaps/Pond')
BOTTOM = identity('Ascensia/manyMaps/pools/pools')
SUMMIT = identity('Celeste/7-Summit')
EPILOGUE = identity('Celeste/8-Epilogue')


def row(map_, role=None, lobby=None, level_set=None, **meta):
    return {**map_, 'lobby_role': role, 'lobby_sid': (lobby or {}).get('sid'), 'level_set': level_set, **meta}


CATALOG = {'maps': [
    row(LOBBY, 'lobby', LOBBY), row(OTHER_LOBBY, 'lobby', OTHER_LOBBY),
    row(MAP_A, 'member', LOBBY), row(MAP_B, 'member', LOBBY), row(SIDE, 'member', LOBBY),
    row(HEART, 'heart_side', LOBBY, clears_lobby_sid=LOBBY['sid']), row(OTHER, 'member', OTHER_LOBBY),
    row(START, level_set='0-Lobby'), row(GATEWAY, level_set='Ascensia'), row(POND, level_set='Ascensia'),
    row(BOTTOM, level_set='Ascensia/manyMaps/pools'), row(SUMMIT, level_set='Celeste'), row(EPILOGUE, level_set='Celeste'),
]}


def fact(sequence, kind, map_, room='first'):
    return {'sequence': sequence, 'kind': kind, 'map': map_, 'room': room, 'ticks': 10}


def goal(kind, map_, **extra):
    return {'kind': kind, 'map': map_, **extra}


class MapTaskTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)

    def task(self, *goals, **rest):
        task = MapTask({'goals': list(goals), **rest}, CATALOG, self.dir, 4)
        return task

    def observe(self, task, *facts, live=None, menu=None, epoch='a', slot=4, frame=10):
        return task.observe({'map_task_owner': task.state['owner'], 'map_task_epoch': epoch,
                             'save': {'slot': slot}, 'map_task_facts': facts,
                             'scene': 'Level' if live else 'Overworld', 'frame': frame,
                             'controllable': live is not None, 'level': live,
                             'menu': {'current': menu, 'ready': menu is not None}, 'saving': False})

    def test_exact_side_sequential_clear_and_return(self):
        task = self.task(goal('clear', MAP_B), goal('clear', SIDE))
        self.assertEqual(task.allowed(), {Map.read(LOBBY), Map.read(MAP_B)})
        self.observe(task, fact(1, 'clear', MAP_A), live=LOBBY)
        self.assertEqual(task.state['index'], 0)
        self.observe(task, fact(2, 'clear', MAP_B), live=MAP_B)
        self.assertNotIn(Map.read(MAP_B), task.allowed())
        self.assertEqual(task.admission()['transit'], [MAP_B])
        self.observe(task, fact(3, 'enter', LOBBY), live=LOBBY)
        self.assertFalse(task.admission()['transit'])
        self.observe(task, fact(4, 'clear', SIDE), live=SIDE)
        self.assertFalse(task.state['completed'])
        self.observe(task, live=LOBBY)
        self.assertTrue(task.state['completed'])
        self.assertEqual([f['map'] for f in task.state['events']], [MAP_B, SIDE])

    def test_heart_side_also_completes_its_lobby_once(self):
        task = self.task(goal('clear', HEART), goal('lobby', LOBBY))
        self.assertIn(Map.read(MAP_B), task.allowed())
        self.assertNotIn(Map.read(OTHER), task.allowed())
        heart_clear = fact(6, 'clear', HEART)
        self.observe(task, heart_clear, live=HEART)
        self.assertEqual(task.state['index'], 2)
        self.observe(task, heart_clear, live=LOBBY)
        self.assertTrue(task.state['completed'])
        self.assertEqual(len(task.state['events']), 1)

    def test_heart_needs_declared_evidence(self):
        task = self.task(goal('lobby', OTHER_LOBBY))
        self.assertTrue(task.status()['unverifiable'])
        self.observe(task, fact(1, 'heart', OTHER_LOBBY), live=OTHER_LOBBY)
        self.assertFalse(task.state['completed'])
        task = self.task(goal('lobby', OTHER_LOBBY, proof={'kind': 'heart', 'map': OTHER_LOBBY}))
        self.observe(task, fact(2, 'heart', OTHER_LOBBY), live=OTHER_LOBBY)
        self.assertFalse(task.state['completed'])
        self.observe(task, menu='OuiChapterPanel', frame=11)
        self.assertTrue(task.state['completed'])

    def test_blocked_lobby_return_is_a_destination_check(self):
        from orchestrator.action_policy import block_note
        note = block_note({'rule_id': 'map_task.lobby_return', 'action': 'return_to_map'})
        self.assertNotIn('没有这项权限', note)
        self.assertIn('未进入目的地', note)
        self.assertIn('request_map_entry', note)
        note = block_note({'rule_id': 'map_task.scope', 'action': 'enter_map', 'actual': OTHER})
        self.assertIn(OTHER['sid'], note)
        self.assertIn('mode 0', note)

    def test_approval_covers_only_exact_target_and_its_lobby(self):
        task = self.task(goal('clear', MAP_B))
        request = task.request(OTHER, '解锁入口')
        same = task.request(OTHER, '重复请求')
        self.assertEqual(request, same)
        self.assertNotIn(Map.read(OTHER), task.allowed())
        task.resolve(request['id'], True)
        self.assertEqual(task.allowed(), {Map.read(m) for m in (LOBBY, MAP_B, OTHER_LOBBY, OTHER)})
        self.assertEqual(task.resolve(request['id'], True)['state'], 'approved')
        with self.assertRaises(ValueError):
            task.resolve(request['id'], False)

    def test_cross_map_target_uses_observed_route_not_menu_or_pond(self):
        task = self.task(goal('enter', BOTTOM), start=START, campaign={'kind': 'level_set_tree', 'id': 'Ascensia'})
        self.assertEqual(task.allowed(), {Map.read(START)})
        self.observe(task, fact(1, 'enter', BOTTOM), live=BOTTOM)
        self.assertFalse(task.state['completed'])
        self.observe(task, fact(2, 'enter', START), live=START)
        self.assertIn(Map.read(GATEWAY), task.allowed())
        self.observe(task, fact(3, 'enter', POND), live=POND)
        self.observe(task, live=None, menu='OuiChapterPanel')
        self.assertFalse(task.state['completed'])
        self.observe(task, fact(4, 'enter', BOTTOM), live=BOTTOM, slot=5)
        self.assertFalse(task.state['completed'])
        self.observe(task, fact(4, 'enter', BOTTOM), live=BOTTOM)
        self.assertTrue(task.state['completed'])

    def test_resume_validates_saved_admissions_before_overwriting_the_checkpoint(self):
        task = self.task(goal('clear', MAP_B))
        request = task.request(OTHER, '投稿图')
        catalog = {'maps': [row for row in CATALOG['maps'] if row['sid'] != OTHER['sid']]}
        for status in ('pending', 'sync_pending', 'granted'):
            if status == 'sync_pending':
                task.resolve(request['id'], True, require_sync=True)
            elif status == 'granted':
                task.confirm_decisions()
            before = task.path.read_bytes()
            with self.subTest(status=status), self.assertRaisesRegex(ValueError, OTHER['sid']):
                MapTask(task.spec, catalog, self.dir, 4)
            self.assertEqual(before, task.path.read_bytes())

    def test_campaign_activation_retires_only_requests_now_in_scope(self):
        task = self.task(goal('enter', BOTTOM), start=START, campaign={'kind': 'level_set_tree', 'id': 'Ascensia'})
        pond = task.request(POND, '前往水池')
        other = task.request(OTHER, '其他图')
        self.observe(task, fact(1, 'enter', START), live=START)
        self.assertEqual(task.request(POND, '查询')['state'], 'allowed')
        self.assertEqual(task.pending_requests(), [other])
        self.assertEqual(load_json(task.path)['requests'][0]['state'], 'covered')
        with self.assertRaisesRegex(ValueError, '过期'):
            task.resolve(pond['id'], False)
        task.resolve(other['id'], False)
        self.assertFalse(task.pending_requests())

    def test_pre_authorized_target_reached_before_start_is_not_credited(self):
        task = self.task(goal('enter', BOTTOM), start=START, allow=[BOTTOM],
                         campaign={'kind': 'level_set_tree', 'id': 'Ascensia'})
        self.observe(task, fact(1, 'enter', BOTTOM), fact(2, 'enter', START), live=START)
        self.assertTrue(task.state['started'])
        self.assertFalse(task.state['completed'])
        self.observe(task, fact(3, 'enter', BOTTOM), live=BOTTOM)
        self.assertTrue(task.state['completed'])

    def test_persist_failure_leaves_same_native_fact_retryable(self):
        task = self.task(goal('enter', MAP_A))
        event = fact(1, 'enter', MAP_A)
        with patch('orchestrator.map_task.write_json', side_effect=OSError('fixture disk error')):
            with self.assertRaises(OSError):
                self.observe(task, event, live=MAP_A)
        self.assertEqual(task.state['sequence'], 0)
        self.assertFalse(task.state['completed'])
        self.observe(task, event, live=MAP_A)
        self.assertTrue(task.state['completed'])

    def test_approval_during_settlement_survives_return(self):
        task = self.task(goal('clear', MAP_A), goal('clear', SIDE))
        self.observe(task, fact(1, 'clear', MAP_A), live=MAP_A)
        request = task.request(OTHER, '第二项目标所需')
        task.resolve(request['id'], True)
        self.observe(task, fact(2, 'enter', LOBBY), live=LOBBY)
        self.assertIn(Map.read(OTHER), task.allowed())

    def test_resume_replays_only_new_facts_and_recovers_from_bridge_release(self):
        task = self.task(goal('enter', MAP_A), goal('clear', MAP_A))
        self.observe(task, fact(8, 'enter', MAP_A), live=MAP_A)
        owner = task.state['owner']
        task = self.task(goal('enter', MAP_A), goal('clear', MAP_A))
        self.assertEqual(task.state['owner'], owner)
        self.assertFalse(self.observe(task, fact(8, 'enter', MAP_A), live=MAP_A))
        self.observe(task, fact(1, 'clear', MAP_A), live=MAP_A, epoch='new')
        self.observe(task, live=LOBBY, epoch='new')
        self.assertTrue(task.state['completed'])

    def test_appending_keeps_the_current_map_scope_and_prior_evidence(self):
        task = self.task(goal('enter', MAP_A), goal('clear', MAP_B), allow=[OTHER_LOBBY])
        first = fact(8, 'enter', MAP_A)
        self.observe(task, first, live=MAP_A)
        self.observe(task, live=LOBBY)
        prior = task.state.copy()

        task = self.task(*task.goals, goal('clear', OTHER), allow=[OTHER_LOBBY])
        self.assertEqual(task.status()['goal']['map'], MAP_B)
        self.assertEqual(task.allowed(), {Map.read(m) for m in (LOBBY, MAP_B, OTHER_LOBBY)})
        self.assertEqual({k: task.state[k] for k in ('owner', 'epoch', 'sequence', 'index', 'events')},
                         {k: prior[k] for k in ('owner', 'epoch', 'sequence', 'index', 'events')})
        self.assertFalse(task.state['completed'])
        self.observe(task, first, live=LOBBY)
        self.assertEqual(task.state['index'], 1)
        self.observe(task, fact(9, 'clear', MAP_B), live=MAP_B)
        self.assertIn(Map.read(OTHER), task.allowed())
        self.observe(task, fact(10, 'enter', LOBBY), live=LOBBY)
        self.assertEqual(task.admission()['transit'], [LOBBY])
        self.assertNotIn(Map.read(LOBBY), task.allowed())
        self.observe(task, live=LOBBY)
        self.assertEqual(task.admission()['transit'], [LOBBY])
        self.observe(task, fact(11, 'enter', OTHER_LOBBY), live=OTHER_LOBBY)
        self.assertEqual(task.admission()['transit'], [])
        self.observe(task, fact(12, 'clear', OTHER), live=OTHER)
        self.observe(task, live=OTHER_LOBBY)
        self.assertTrue(task.state['completed'])
        self.assertEqual(task.state['index'], 3)

    def test_summit_defaults_to_epilogue_but_explicit_skip_keeps_native_route(self):
        self.assertEqual(validate_task({'goals': [goal('clear', SUMMIT)]})['goals'],
                         [goal('clear', SUMMIT), goal('clear', EPILOGUE)])
        task = self.task(goal('clear', SUMMIT), include_epilogue=False)
        self.assertNotIn(Map.read(EPILOGUE), task.allowed())
        self.assertEqual(task.admission()['routes'], [{'source': SUMMIT, 'target': EPILOGUE}])
        self.observe(task, fact(1, 'clear', SUMMIT), live=SUMMIT)
        self.observe(task, fact(2, 'enter', EPILOGUE), live=EPILOGUE)
        self.assertTrue(task.state['completed'])

    def test_map_task_prompt_builds_and_explains_level_set_switching(self):
        import itertools
        from orchestrator.config import RunConfig
        from orchestrator.prompt_guide import guide_document
        from orchestrator.prompting import play_prompt
        from orchestrator.run import restore_task_flags

        def prompt(**extra):
            cfg = RunConfig(agent='fixture', save='fixture', model='opus')
            cfg.cutscene_mode = 'agent'
            for key, value in extra.items():
                setattr(cfg, key, value)
            return play_prompt(cfg)

        task = validate_task({'goals': [goal('clear', MAP_B)]})
        hint = 'U/D 切换到上一个或下一个地图集'
        for mode, engine in itertools.product(('explore', 'speedrun'), ('claude', 'codex')):
            with self.subTest(mode=mode, engine=engine):
                text = prompt(mode=mode, engine=engine, map_task=task, play_scope='map_task')
                self.assertIn(hint, text)
                self.assertIn('申请范围外地图', text)
                self.assertIn(('celeste_' if engine == 'codex' else '') + 'request_map_entry：申请范围外地图', text)
                self.assertNotIn('{tool:', text)
                self.assertNotIn('提交达成报告', text)
                plain = prompt(mode=mode, engine=engine)
                self.assertNotIn(hint, plain)
                self.assertNotIn('申请范围外地图', plain)
                cfg = RunConfig(agent='fixture', save='fixture', model='opus', engine=engine,
                                mode=mode, map_task=task, play_scope='map_task', cutscene_mode='agent')
                flags = restore_task_flags(cfg, previous={'state': {'map_task': task}})
                resumed = guide_document(cfg, include_task=flags['include_task'])
                self.assertIn(hint, resumed['documents']['guide.md'])
                self.assertIn(MAP_B['sid'], resumed['documents']['guide.md'])

    def test_console_launch_to_run_config_without_legacy_target(self):
        spec = {'goals': [goal('clear', MAP_B)]}
        argv = build({'agent': 'fixture', 'mode': 'explore', 'sim': False, 'map_task': spec,
                      'save': {'name': 'fixture', 'slot': 4}})
        self.assertIn('--map-task', argv)
        self.assertNotIn('--chapter', argv)
        self.assertNotIn('--chapters', argv)
        with patch.object(sys, 'argv', ['orchestrator.run', *argv]):
            cfg, _ = parse_args()
        self.assertEqual(cfg.map_task, json.loads(argv[argv.index('--map-task') + 1]))
        self.assertEqual(cfg.play_scope, 'map_task')
        self.assertEqual(cfg.completion_policy, 'stop')
        self.assertEqual(cfg.cutscene_mode, 'agent')
        self.assertEqual(cfg.action_permissions, {'restart_chapter': True, 'return_to_map': True, 'save_quit': False})

        options = {'agent': 'fixture', 'mode': 'explore', 'sim': False, 'map_task': spec,
                   'save': {'name': 'fixture', 'slot': 4}, 'action_permissions':
                   {'return_to_map': False, 'save_quit': False}}
        with patch.object(sys, 'argv', ['orchestrator.run', *build(options)]):
            overridden, _ = parse_args()
        self.assertEqual(overridden.action_permissions, {'restart_chapter': True, **options['action_permissions']})

        error = StringIO()
        with patch.object(sys, 'argv', ['orchestrator.run', *argv, '--completion-policy', 'continue']), \
             redirect_stderr(error), self.assertRaises(SystemExit):
            parse_args()
        self.assertIn('地图任务须在全部目标达成后结束试玩', error.getvalue())

    def test_resume_requires_the_saved_map_task(self):
        task = validate_task({'goals': [goal('clear', MAP_B)]})
        state = {'agent': 'fixture', 'save': 'fixture', 'save_slot': 4, 'engine': 'codex', 'sim': False,
                 'mode': 'explore', 'play_scope': 'map_task', 'cutscene_mode': 'agent'}
        with tempfile.TemporaryDirectory() as folder:
            argv = ['orchestrator.run', '--agent', 'fixture', '--save', 'fixture', '--resume', folder, '--no-agent']
            previous = {'state': {**state, 'map_task': task}, 'metrics': {}, 'dir': Path(folder)}
            with patch.object(sys, 'argv', argv), patch('orchestrator.run.load_previous', return_value=previous):
                cfg, _ = parse_args()
                self.assertEqual(cfg.map_task, task)
                for damaged, message in (({}, '地图任务须提供 goals'),
                                         ({'map_task': None}, '地图任务须提供 goals'),
                                         ({'map_task': {}}, '须选 1～100 个顺序地图目标')):
                    previous['state'] = {**state, **damaged}
                    error = StringIO()
                    with self.subTest(damaged=damaged), redirect_stderr(error), self.assertRaises(SystemExit):
                        parse_args()
                    self.assertIn(message, error.getvalue())

    def test_resume_only_allows_appending_to_original_map_task(self):
        task = validate_task({'start': LOBBY, 'goals': [goal('clear', MAP_B)], 'allow': [OTHER_LOBBY]})
        extended = {**task, 'goals': [*task['goals'], goal('clear', OTHER)]}
        state = {'agent': 'fixture', 'save': 'fixture', 'save_slot': 4, 'engine': 'codex', 'sim': False,
                 'mode': 'explore', 'play_scope': 'map_task', 'cutscene_mode': 'agent', 'map_task': task}
        argv = ['orchestrator.run', '--agent', 'fixture', '--save', 'fixture', '--resume', str(self.dir), '--no-agent']
        previous = {'state': state, 'metrics': {}, 'dir': self.dir}
        progress = self.task(*task['goals'], start=LOBBY, allow=[OTHER_LOBBY])
        with patch('orchestrator.run.load_previous', return_value=previous):
            with patch.object(sys, 'argv', [*argv, '--map-task', json.dumps(extended)]):
                cfg, _ = parse_args()
            self.assertEqual(cfg.map_task, extended)
            for changed in ({**extended, 'goals': list(reversed(extended['goals']))},
                            {**extended, 'allow': [OTHER]}, {**extended, 'start': OTHER_LOBBY}):
                with self.subTest(changed=changed), patch.object(sys, 'argv', [*argv, '--map-task', json.dumps(changed)]), \
                     redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit):
                    parse_args()
                self.assertIn('地图任务只能在末尾追加', error.getvalue())
            self.observe(progress, fact(1, 'enter', LOBBY), fact(2, 'clear', MAP_B), live=MAP_B)
            with patch.object(sys, 'argv', [*argv, '--map-task', json.dumps(extended)]), \
                 redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit):
                parse_args()
            self.assertIn('原地图目标已全部登记完成', error.getvalue())

    def test_new_task_rejection_keeps_frozen_run_and_calls_back(self):
        from orchestrator import lines, run
        frozen = self.dir / 'runs' / 'fixture' / '20261210-011000'
        frozen.mkdir(parents=True)
        write_json(frozen / 'run_state.json', {'bridge_port': 47774})
        lines.publish_latest(frozen, 47774, root=self.dir)
        hello = {'map_task': True, 'campaign_catalog': 1, 'chapter_recording': 1}
        client = Mock()
        client.call.side_effect = lambda kind: hello if kind == 'hello' else {'catalog_version': 1, **CATALOG}
        args = ['orchestrator.run', '--agent', 'fixture', '--save', 'fixture', '--no-agent', '--no-record',
                '--save-slot', '4', '--pause-callback-command', 'fixture-only', '--map-task',
                json.dumps({'goals': [goal('clear', identity('absent'))]})]
        with (patch.object(sys, 'argv', args), patch.object(run, 'REPO_ROOT', self.dir),
              patch('tools.bridge_client.BridgeClient', return_value=client),
              patch('orchestrator.bridge_requirements.preflight_bridge', return_value=hello),
              patch('orchestrator.run.port_free', return_value=True), patch('orchestrator.parked_run.check_reserved_slot'),
              patch('orchestrator.pause_callback.PauseCallback.notify') as notify,
              patch('orchestrator.run.enter_save') as enter, self.assertRaisesRegex(ValueError, '未加载地图')):
            run.main()
        enter.assert_not_called()
        notify.assert_called_once()
        self.assertEqual(lines.latest_run(47774, root=self.dir), frozen)
        self.assertEqual(lines.latest_run(root=self.dir), frozen)
        self.assertEqual(len(list(frozen.parent.glob('*/controller_error.txt'))), 1)

    def test_successor_resume_keeps_extension_progress_and_slot_ports(self):
        from orchestrator import lines, run
        from orchestrator.chat import successor_run
        source = self.dir / 'original'
        source.mkdir()
        task = MapTask({'goals': [goal('enter', MAP_B), goal('clear', MAP_B)]}, CATALOG, source, 4)
        state = {'agent': 'fixture', 'save': 'fixture', 'save_slot': 4, 'engine': 'codex', 'sim': False,
                 'mode': 'explore', 'play_scope': 'map_task', 'cutscene_mode': 'agent', 'map_task': task.spec,
                 'bridge_port': 47784, 'mcp_port': 47781}
        write_json(source / 'run_state.json', state)
        write_json(source / 'metrics.json', {})
        write_json(source / 'campaign_catalog.json', CATALOG)
        self.observe(task, fact(1, 'enter', MAP_B), live=MAP_B)
        task.append_goal(goal('clear', OTHER), 2)
        task.resolve(task.request(SIDE, '前置')['id'], True)
        target = successor_run(source)
        self.assertEqual(load_json(target / 'map_task.json'), load_json(task.path))
        self.assertEqual(load_json(target / 'campaign_catalog.json'), CATALOG)
        argv = ['orchestrator.run', '--agent', 'fixture', '--save', 'fixture', '--no-agent', '--no-record',
                '--resume=' + str(target)]
        with patch.object(sys, 'argv', argv.copy()), patch('orchestrator.game_process.hold_cli_controller_lease') as lease:
            run.claim_controller_lease()
            lease.assert_called_once_with(bridge_port=47784)
            cfg, args = parse_args()
        self.assertEqual((cfg.bridge_port, cfg.mcp_port), (47784, 47781))
        with (patch.object(sys, 'argv', [*argv[:-1], '--resum=' + str(target)]),
              redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit)):
            parse_args()
        self.assertIn('--resum=', error.getvalue())
        self.assertEqual(lines.controller_ports(argv + ['--bridge-port=47888', '--mcp-port', '47891']), (47888, 47891))
        hello = {'map_task': True, 'campaign_catalog': 1, 'chapter_recording': 1}
        client = Mock()
        client.call.side_effect = lambda kind: hello if kind == 'hello' else {'catalog_version': 1, **CATALOG}
        with (patch('tools.bridge_client.BridgeClient', return_value=client),
              patch('orchestrator.bridge_requirements.preflight_bridge', return_value=hello)):
            run.prepare_game_start(cfg, args, args.previous)
        run.start_map_task(cfg, self.dir / 'resumed')
        self.assertEqual(load_json(cfg._map_task_runtime.path), load_json(task.path))

    def test_resume_adopts_one_checkpoint_even_if_an_append_arrives_after_parsing(self):
        from orchestrator.run import _main

        original = self.task(goal('clear', MAP_B))
        state = {'agent': 'fixture', 'save': 'fixture', 'save_slot': 4, 'engine': 'codex', 'sim': False,
                 'mode': 'explore', 'play_scope': 'map_task', 'cutscene_mode': 'agent', 'map_task': original.spec}
        write_json(self.dir / 'run_state.json', state)
        write_json(self.dir / 'metrics.json', {})
        argv = ['orchestrator.run', '--agent', 'fixture', '--save', 'fixture', '--resume', str(self.dir),
                '--no-agent', '--no-record']
        with patch.object(sys, 'argv', argv):
            cfg, args = parse_args()
        with patch.object(sys, 'argv', [*argv, '--map-task', json.dumps(original.spec)]):
            explicit, explicit_args = parse_args()

        target = goal('clear', OTHER)
        original.append_goal(target, 1)
        self.observe(original, fact(1, 'clear', MAP_B), live=MAP_B)
        destination = self.dir / 'resumed'
        hello = {'map_task': True, 'campaign_catalog': 1, 'chapter_recording': 1}
        client = Mock()
        client.call.side_effect = lambda kind: hello if kind == 'hello' else {'catalog_version': 1, **CATALOG}

        with patch('tools.bridge_client.BridgeClient', return_value=client), \
             patch('orchestrator.bridge_requirements.preflight_bridge', return_value=hello), \
             patch('orchestrator.run.port_free', return_value=True), \
             patch('orchestrator.parked_run.check_reserved_slot'), \
             patch('orchestrator.run.make_run_dir', return_value=destination) as make_run, \
             patch('orchestrator.lines.publish_latest', side_effect=InterruptedError('fixture before game or recorder')):
            with self.assertRaisesRegex(ValueError, '须保持原目标顺序'):
                _main(explicit, explicit_args)
            make_run.assert_not_called()
            with self.assertRaisesRegex(InterruptedError, 'fixture before game or recorder'):
                _main(cfg, args)

        self.assertEqual(cfg.map_task['goals'], [goal('clear', MAP_B), target])
        self.assertEqual(load_json(destination / 'map_task.json'), load_json(original.path))


class MapTaskRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from orchestrator.codex_agent import CodexRunner
        from orchestrator.config import RunConfig
        from orchestrator.game_session import GameSession
        from orchestrator.metrics import Metrics
        from orchestrator.server import build_server

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        run = Path(directory.name)
        spec = {'goals': [goal('clear', MAP_B)]}
        cfg = RunConfig(agent='fixture', save='fixture', model='fixture', play_scope='map_task',
                        cutscene_mode='agent', map_task=spec)
        metrics = Metrics(run / 'metrics.json', 'fixture', 'fixture', 'medium', 600)
        self.session = GameSession(cfg, run, metrics)
        self.addCleanup(self.session.close, release=False)
        self.task = self.session.map_task = MapTask(spec, CATALOG, run, 4)
        self.session.client = Mock(sock=None)
        self.runner = CodexRunner(cfg, run, self.session, metrics, 'fixture', game_server=build_server(self.session))
        self.addCleanup(self.runner.close_events)
        self.runner.session_id = 'fixture-thread'
        self.control_task = asyncio.create_task(self.runner._controls())
        self.addAsyncCleanup(self.stop_controls)

    async def stop_controls(self):
        self.control_task.cancel()
        await asyncio.gather(self.control_task, return_exceptions=True)

    def observations(self, *, live=None, scene='Level', menu=None, slot=4, facts=()):
        return {'scene': scene, 'level': live, 'menu': {'current': menu, 'ready': menu is not None},
                'save': {'slot': slot}, 'frame': 16, 'map_task_owner': self.task.state['owner'],
                'map_task_epoch': 'fixture-epoch', 'map_task_facts': facts}

    async def action(self, kind, text=''):
        return await self.action_result(self.runner.control.enqueue(kind, text))

    async def action_result(self, ident):
        async with asyncio.timeout(3):
            while True:
                if self.control_task.done():
                    self.control_task.result()
                rows = self.runner.control.snapshot()['actions']
                row = next(item for item in rows if item['id'] == ident)
                if row['status'] not in {'queued', 'working'}:
                    return row
                await asyncio.sleep(.02)

    async def request(self, target):
        return await self.runner._request('item/tool/call', {
            'tool': 'celeste_request_map_entry', 'arguments': {**target, 'reason': '核对目标路径'}})

    async def resume_from(self, obs):
        self.session.client.call.return_value = {'obs': obs}
        return await self.action('resume')

    async def test_private_hud_approves_retries_and_appends_without_http_writes(self):
        from urllib.error import HTTPError
        from orchestrator.control import RunControl
        from overlay.player_control_pipe import serve
        from overlay.server import start_in_thread
        try:
            from playwright.async_api import async_playwright, expect
        except ImportError:
            self.skipTest('浏览器测试需要 Playwright')

        run = self.session.run_dir
        (run / 'private_hud_control').touch()
        write_json(run / 'campaign_catalog.json', CATALOG)
        write_json(run / 'run_state.json', {'agent': 'fixture', 'engine': 'codex', 'play_scope': 'map_task'})
        self.runner.control = RunControl(run)
        request = self.session.request_map_entry(**OTHER, reason='另一座大厅')
        self.runner._publish_control_state()
        service = start_in_thread(0, pinned=run)
        self.addCleanup(service.server_close)
        self.addAsyncCleanup(asyncio.to_thread, service.shutdown)
        base = f'http://127.0.0.1:{service.server_port}'
        for kind, data in [('map_task_entry', {'id': request['id'], 'approve': True}),
                           ('map_task_append', {'goal': goal('clear', OTHER), 'expected_total': 1})]:
            payload = json.dumps({'run': str(run), 'kind': kind, 'text': json.dumps(data)}).encode()
            with self.assertRaises(HTTPError) as error:
                await asyncio.to_thread(urlopen, Request(base + '/api/control', data=payload,
                                        headers={'Content-Type': 'application/json'}), timeout=4)
            with error.exception:
                self.assertIn('专用 HUD', json.load(error.exception)['error'])
        self.assertEqual(self.runner.control.pending(), [])

        def submit(directory, kind, text):
            replies = StringIO()
            serve(run, [json.dumps([directory, kind, text])], replies)
            return json.loads(replies.getvalue())

        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as error:
                self.skipTest(f'Chromium unavailable: {error}')
            try:
                page = await browser.new_page()
                await page.expose_function('submitOnPipe', submit)
                await page.add_init_script('window.pywebview={api:{player_control:window.submitOnPipe}}')
                await page.goto(base + '/hud')
                self.session.client.call.side_effect = OSError('sync lost')
                await page.get_by_role('button', name='批准', exact=True).click()
                receipt = page.locator('#mapActionStatus')
                await expect(receipt).to_contain_text('尚未确认桥接同步')
                self.session.client.call.side_effect = None
                await page.get_by_role('button', name='重试同步').click()
                await expect(receipt).to_contain_text('已批准')
                self.assertIn(Map.read(OTHER), self.task.allowed())
                self.assertFalse(self.task.unsynced_decisions())
                self.session.request_map_entry(**SIDE, reason='另一条路')
                self.session.client.call.side_effect = OSError('sync lost')
                await page.get_by_role('button', name='拒绝', exact=True).click()
                await expect(receipt).to_contain_text('尚未确认桥接同步')
                self.session.client.call.side_effect = None
                self.session._flush_map_task_admission()
                await expect(page.get_by_role('button', name='重试同步')).to_have_count(0)
                await expect(receipt).not_to_contain_text('重试同步')
                self.assertNotIn(Map.read(SIDE), self.task.allowed())
                await page.click('#loadLiveMapCatalog')
                await page.select_option('#liveMapTaskMap', '0')
                await page.select_option('#liveMapTaskKind', 'lobby')
                await page.select_option('#liveMapTaskProof', 'heart')
                await page.click('#appendLiveMapGoal')
                await expect(receipt).to_contain_text('已追加')
                await expect(page.locator('#mapTaskRemaining')).to_contain_text('完成大厅')
                self.assertEqual(self.task.goals[-1], goal('lobby', LOBBY, proof=goal('heart', LOBBY)))
                await page.goto('about:blank')
            finally:
                await browser.close()

    async def test_console_appends_to_running_task_and_player_observes_new_queue(self):
        from overlay.server import start_in_thread

        run = self.session.run_dir
        write_json(run / 'campaign_catalog.json', CATALOG)
        write_json(run / 'run_state.json', {'agent': 'fixture', 'save': 'fixture', 'save_slot': 4, 'engine': 'codex',
                                           'sim': False, 'mode': 'explore', 'play_scope': 'map_task',
                                           'cutscene_mode': 'agent', 'map_task': self.task.spec})
        write_json(run / 'metrics.json', {})
        self.runner._publish_control_state()
        service = start_in_thread(0, pinned=run)
        self.assertIsNotNone(service)
        self.addCleanup(service.server_close)
        self.addAsyncCleanup(asyncio.to_thread, service.shutdown)
        base = f'http://127.0.0.1:{service.server_address[1]}'

        def get(request):
            with urlopen(request, timeout=3) as response:
                return json.load(response)

        self.assertEqual(await asyncio.to_thread(get, base + '/api/control/map-catalog'),
                         {'run': str(run), 'maps': CATALOG['maps']})
        self.runner.turn_active = True
        self.runner.turn_id = 'ongoing'
        before = self.task.admission()
        old_progress = dict(self.task.state)
        target = goal('clear', OTHER)
        payload = json.dumps({'run': str(run), 'kind': 'map_task_append', 'chat_only': False,
                              'text': json.dumps({'goal': target, 'expected_total': 1})}).encode()
        request = Request(base + '/api/control', data=payload, headers={'Content-Type': 'application/json'})
        first = await asyncio.to_thread(get, request)
        self.assertEqual((await self.action_result(first['id']))['status'], 'submitted')
        snapshot = await asyncio.to_thread(get, f"{base}/api/control?map_append_id={first['id']}")
        self.assertEqual(snapshot['control']['map_append_receipt']['status'], 'submitted')
        retry = await asyncio.to_thread(get, request)
        self.assertIn('目标列表已变化', (await self.action_result(retry['id']))['detail'])
        self.assertEqual(self.task.admission(), before)
        self.assertEqual(self.task.state, old_progress)
        self.assertFalse(self.runner.paused)
        self.assertEqual(self.runner.turn_id, 'ongoing')
        self.assertFalse(self.runner.pending_messages)
        self.session.client.call.assert_not_called()

        argv = ['orchestrator.run', '--agent', 'fixture', '--save', 'fixture', '--resume', str(run), '--no-agent']
        with patch.object(sys, 'argv', argv):
            resumed, _ = parse_args()
        self.assertEqual(resumed.map_task['goals'], [goal('clear', MAP_B), target])
        status = {'current': 'OuiChapterSelect', 'ready': True}
        self.session.client.call.return_value = {'obs': {**self.observations(scene='Overworld'), 'menu': status}}
        result = await self.runner._request('item/tool/call', {'tool': 'celeste_observe', 'arguments': {}})
        self.assertTrue(result['success'], result)
        prefix = '当前地图目标状态\n'
        observed = next(json.loads(row['text'][len(prefix):]) for row in result['contentItems']
                        if row.get('text', '').startswith(prefix))
        self.assertEqual(observed['goal'], goal('clear', MAP_B))
        self.assertEqual(observed['remaining'], [dict(target, name=OTHER['sid'], side=None)])

        self.session.client.call.reset_mock()
        self.session._commit_map_task(self.observations(live=MAP_B, facts=[fact(1, 'clear', MAP_B)]))
        self.assertFalse(self.session.done)
        self.assertIn(Map.read(OTHER), self.task.allowed())

    async def test_append_in_pause_rejects_invalid_goals_and_handles_failed_persistence(self):
        self.runner.paused = True
        target = goal('clear', OTHER)
        request = json.dumps({'goal': target, 'expected_total': 1})
        original = load_json(self.task.path)
        invalid = await self.action('map_task_append', json.dumps({'goal': goal('clear', identity('absent')),
                                                                   'expected_total': 1}))
        self.assertEqual(invalid['status'], 'error')
        self.assertIn('游戏未加载地图', invalid['detail'])
        with patch('orchestrator.map_task.write_json', side_effect=OSError('fixture write error')):
            failed = await self.action('map_task_append', request)
        self.assertEqual(failed['status'], 'error')
        self.assertIn('fixture write error', failed['detail'])
        self.assertEqual(load_json(self.task.path), original)
        self.assertEqual(len(self.task.goals), 1)
        self.assertEqual((await self.action('map_task_append', request))['status'], 'submitted')
        self.assertTrue(self.runner.paused)
        self.assertEqual(load_json(self.task.path)['spec']['goals'][-1], target)
        self.session.client.call.assert_not_called()
        self.assertEqual((await self.action('resume'))['status'], 'submitted')
        self.assertIn('默认 observe 会显示当前和后续地图目标', self.runner.resume_notice)

    async def test_append_rejects_a_final_clear_still_in_settlement(self):
        self.session._commit_map_task(self.observations(live=MAP_B, facts=[fact(1, 'clear', MAP_B)]))
        self.assertFalse(self.session.done)
        rejected = await self.action('map_task_append', json.dumps({'goal': goal('clear', OTHER), 'expected_total': 1}))
        self.assertEqual(rejected['status'], 'error')
        self.assertIn('原地图目标已全部登记完成', rejected['detail'])
        self.assertEqual(len(self.task.goals), 1)

    async def test_shutdown_waits_for_claimed_append_and_rejects_unclaimed_requests(self):
        started, continue_worker = threading.Event(), threading.Event()
        append = self.session.append_map_goal

        def hold_before_append(*args):
            started.set()
            self.assertTrue(continue_worker.wait(3))
            append(*args)

        target = goal('clear', OTHER)
        with patch.object(self.session, 'append_map_goal', side_effect=hold_before_append):
            ident = self.runner.control.enqueue('map_task_append', json.dumps({'goal': target, 'expected_total': 1}))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                for _ in range(3):
                    self.control_task.cancel()
                    await asyncio.sleep(0)
                self.assertFalse(self.control_task.done())
                self.assertEqual(len(load_json(self.task.path)['spec']['goals']), 1)
                waiting = self.runner.control.enqueue('map_task_append', json.dumps({'goal': target, 'expected_total': 2}))
                for _ in range(10):
                    self.runner.control.enqueue('pause')
            finally:
                continue_worker.set()
            await asyncio.gather(self.control_task, return_exceptions=True)
        self.runner.control.heartbeat(stopped=True)
        snapshot = self.runner.control.snapshot(map_append_id=waiting)
        self.assertNotIn(ident, {row['id'] for row in snapshot['actions']})
        self.assertEqual(snapshot['map_append_receipt']['status'], 'error')
        self.assertFalse(self.runner.control.begin_map_append(waiting))
        action = self.runner.control.snapshot(map_append_id=ident)['map_append_receipt']
        self.assertEqual(action['status'], 'submitted')
        self.assertEqual(load_json(self.task.path)['spec']['goals'][-1], target)

    async def test_append_waiting_for_game_lock_does_not_delay_stop(self):
        game_locked, release_game, append_waiting = (threading.Event() for _ in range(3))
        append = self.session.append_map_goal

        def hold_game_lock():
            with self.session.lock:
                game_locked.set()
                self.assertTrue(release_game.wait(5))

        def attempt_append(*args):
            append_waiting.set()
            append(*args)

        with patch.object(self.session, 'append_map_goal', side_effect=attempt_append):
            async with self.runner.action_lock:
                game = asyncio.create_task(asyncio.to_thread(hold_game_lock))
                try:
                    self.assertTrue(await asyncio.to_thread(game_locked.wait, 3))
                    request = json.dumps({'goal': goal('clear', OTHER), 'expected_total': 1})
                    append_id = self.runner.control.enqueue('map_task_append', request)
                    self.assertTrue(await asyncio.to_thread(append_waiting.wait, 3))
                    stop_id = self.runner.control.enqueue('stop')
                    self.assertTrue(await asyncio.to_thread(self.session.goals.stop_motion.wait, 3))
                finally:
                    release_game.set()
                    await game
            self.assertEqual((await self.action_result(stop_id))['status'], 'submitted')
            self.assertEqual((await self.action_result(append_id))['status'], 'error')
        self.assertEqual(len(self.task.goals), 1)

    async def test_live_request_and_scoped_recovery_after_approval(self):
        request = await self.request(OTHER_LOBBY)
        self.assertTrue(request['success'])
        lobby_id = json.loads(request['contentItems'][0]['text'])['id']
        # This legitimate request does not cover the actual crossed map's SID and mode.
        lobby_approval = await self.action('map_task_entry', json.dumps({'id': lobby_id, 'approve': True}))
        self.assertEqual(lobby_approval['status'], 'submitted')
        outside = self.observations(live=OTHER, facts=[fact(1, 'clear', OTHER)])
        self.session._commit_map_task(outside)
        self.assertEqual((await self.resume_from(outside))['status'], 'error')
        self.assertTrue(self.runner.paused)
        self.session.token_observation_required = True

        invalid = await self.request(SIDE)
        self.assertFalse(invalid['success'])
        self.assertIn('最近观测到的越界地图', invalid['contentItems'][0]['text'])
        request = await self.request(OTHER)
        self.assertTrue(request['success'])
        ident = json.loads(request['contentItems'][0]['text'])['id']
        approved = await self.action('map_task_entry', json.dumps({'id': ident, 'approve': True}))
        self.assertEqual(approved['status'], 'submitted')
        self.assertTrue(self.runner.paused)

        self.session.client.call.reset_mock()
        self.assertEqual((await self.resume_from(outside))['status'], 'submitted')
        self.assertFalse(self.runner.paused)
        self.assertIsNone(self.session._map_task_scope_fault)
        self.assertTrue(self.session.token_observation_required)
        self.assertIn(Map.read(OTHER), self.task.allowed())
        self.assertNotIn(Map.read(SIDE), self.task.allowed())
        self.assertFalse(self.task.state['events'])
        self.assertEqual(self.session.client.call.call_args_list, [
            call('observe', image=False, entities=False, tiles=False), call('map_task_admission', **self.task.admission(),
                verify_context=True, image=False, entities=False, tiles=False)])

    async def test_unverified_reentry_holds_and_settled_chapter_menu_can_resume(self):
        self.session._commit_map_task(self.observations(live=OTHER))
        for obs in (self.observations(scene='LevelLoader'), self.observations(live=MAP_B, slot=5),
                    self.observations(scene='Overworld'),
                    {**self.observations(live=MAP_B), 'map_task_owner': 'wrong-owner'}):
            with self.subTest(obs=obs):
                resumed = await self.resume_from(obs)
                self.assertEqual(resumed['status'], 'error')
                self.assertTrue(self.runner.paused)
        menu = self.observations(scene='Overworld', menu='OuiChapterSelect')
        self.session.client.call.side_effect = lambda cmd, **_: {'obs': menu if cmd == 'observe'
            else self.observations(scene='LevelLoader')}
        self.assertEqual((await self.action('resume'))['status'], 'error')
        self.assertTrue(self.runner.paused)

        admission_calls = 0

        def intermittent_admission(cmd, **_):
            nonlocal admission_calls
            if cmd == 'observe':
                return {'obs': menu}
            admission_calls += 1
            if admission_calls == 1:
                raise OSError('fixture bridge admission error')
            return {'obs': menu}

        self.session.client.call.side_effect = intermittent_admission
        first, second = (self.runner.control.enqueue('resume') for _ in range(2))
        self.assertEqual((await self.action_result(first))['status'], 'error')
        self.assertEqual((await self.action_result(second))['status'], 'submitted')
        self.assertEqual(admission_calls, 2)
        self.assertEqual(sum(row['kind'] == 'pause' for row in self.runner.control.snapshot()['actions']), 1)
        self.assertFalse(self.runner.paused)
        self.assertNotIn(Map.read(OTHER), self.task.allowed())

    async def test_already_settled_goal_map_is_not_an_open_transit_route(self):
        self.task = self.session.map_task = MapTask({'goals': [goal('clear', MAP_B), goal('clear', SIDE)]},
                                                    CATALOG, self.session.run_dir, 4)
        self.session._commit_map_task(self.observations(live=MAP_B, facts=[fact(1, 'clear', MAP_B)]))
        self.assertEqual(self.task.admission()['transit'], [MAP_B])
        self.session._commit_map_task({**self.observations(live=SIDE), 'controllable': True})
        self.assertEqual(self.task.admission()['transit'], [])
        self.session._commit_map_task(self.observations(live=MAP_B))
        self.assertEqual(self.session._map_task_scope_map, Map.read(MAP_B))
        self.assertIn('范围外地图', self.session._map_task_scope_fault)

    async def test_midplan_native_clear_keeps_session_running_through_settlement(self):
        self.task = self.session.map_task = MapTask({'goals': [goal('clear', MAP_B), goal('clear', SIDE)]},
                                                    CATALOG, self.session.run_dir, 4)
        first_clear = fact(1, 'clear', MAP_B)
        finished_level = {**self.observations(live={**MAP_B, 'completed': True}, facts=[first_clear]),
                          'controllable': False, 'saving': False}
        self.session._commit_completion(finished_level)
        self.assertEqual(self.task.state['index'], 1)
        self.assertEqual(self.task.admission()['transit'], [MAP_B])

        # A subsequent act can see a second native complete stop during the fade.
        self.session._handle_events({'events': [{'type': 'complete'}]}, finished_level)
        obs, _, used, notes = self.session._auto_advance(finished_level, None)
        self.assertFalse(self.session.done, 'the first map must not end a two-map task')
        self.assertIs(obs, finished_level)
        self.assertEqual(used, 0)
        self.assertTrue(any('余下地图目标' in note for note in notes))
        self.assertFalse(self.session.metrics.state.splits)

        results = {**self.observations(scene='AreaComplete', facts=[first_clear]), 'saving': False}
        self.session._auto_advance(results, None, story_mode='auto')
        self.assertFalse(self.session.done)
        self.assertFalse(any(c.args[0] == 'step' for c in self.session.client.call.call_args_list))

        settled = {**self.observations(live=LOBBY), 'controllable': True, 'saving': False}
        self.session._commit_completion(settled)
        self.assertEqual(self.task.admission()['transit'], [])
        self.session._commit_completion({**self.observations(live={**SIDE, 'completed': True},
                                                             facts=[fact(2, 'clear', SIDE)]), 'saving': False})
        self.assertFalse(self.session.done)
        self.session._commit_completion(settled)
        self.assertTrue(self.session.done)
        self.assertEqual(self.session.done_reason, '地图目标达成')

    async def test_player_act_does_not_stop_on_each_frame_of_map_settlement(self):
        self.task = self.session.map_task = MapTask({'goals': [goal('clear', MAP_B), goal('clear', SIDE)]},
                                                    CATALOG, self.session.run_dir, 4)
        self.session.cfg.thought_lead_s = 0
        self.runner.turn_id = 'fixture-turn'
        self.runner.turn_active = True
        self.runner.turn_done.clear()
        clear = fact(1, 'clear', MAP_B)
        level = {**MAP_B, 'room': 'heart', 'chapterTimeTicks': 120_000_000, 'deaths': 0, 'deathsInRoom': 0,
                 'camera': [0, 0], 'bounds': [0, 0, 320, 180]}
        before = {**self.observations(live={**level, 'completed': False}),
                  'controllable': False, 'saving': False}
        finished = {**self.observations(live={**level, 'completed': True}, facts=[clear]),
                    'frame': 17, 'controllable': False, 'saving': False}
        ready = {**finished, 'frame': 57, 'storyInput': 'confirm'}
        results = {**self.observations(scene='AreaComplete', facts=[clear]), 'frame': 97, 'saving': False}
        lobby = {**self.observations(live={**level, **LOBBY, 'room': 'lobby', 'completed': False}),
                 'frame': 137, 'controllable': True, 'saving': False}
        self.session.last_obs = before
        stop_lists = []

        def bridge(command, **args):
            if command != 'step':
                return {'obs': self.session.last_obs}
            stop = args['stop_on']
            stop_lists.append(stop)
            if len(stop_lists) == 1:
                outcome, consumed, obs = 'map_task_boundary', 1, finished
            elif 'complete' in stop and self.session.last_obs.get('scene') == 'Level':
                outcome, consumed, obs = 'complete', 1, finished
            elif len(stop_lists) == 2:
                outcome, consumed, obs = 'story_input', 40, ready
            elif len(stop_lists) == 3:
                outcome, consumed, obs = 'done', 40, results
            else:
                outcome, consumed, obs = 'done', 40, lobby
            events = ([{'type': 'complete', 'frame': frame} for frame in range(obs['frame'] - consumed + 1, obs['frame'] + 1)]
                      if obs is not lobby else [])
            return {'obs': obs, 'result': {'consumed': consumed, 'planned': 40, 'stop': outcome,
                                           'events': events, 'deviation': None}}

        self.session.client.call.side_effect = bridge
        replies = []
        for i, inputs in enumerate((['40'], ['40'], ['1,C', '39'], ['1,C', '39'])):
            response = await self.runner._rpc_request('item/tool/call', {
                'threadId': self.runner.session_id, 'turnId': self.runner.turn_id, 'callId': f'settle-{i}',
                'tool': 'celeste_act', 'arguments': {
                'inputs': inputs, 'thought': '推进水晶心结算', 'stop_on': ['story_input', 'controllable']}})
            self.assertTrue(response['success'], response)
            replies.append('\n'.join(item['text'] for item in response['contentItems'] if item['type'] == 'inputText'))
        self.assertEqual(len(stop_lists), 4)
        self.assertIn('complete', stop_lists[0])
        self.assertNotIn('complete', stop_lists[1])
        self.assertIn('本次未执行的输入：["39"]', replies[0])
        self.assertIn('余下地图目标', replies[0])
        self.assertIn('当前剧情输入节点：confirm', replies[1])
        self.assertIn('执行了 40/40 帧', replies[2])
        self.assertNotIn('帧 58 章节完成；帧 59 章节完成', replies[2])
        self.assertIn('房间 lobby', replies[3])
        self.assertEqual(self.session.metrics.state.frames_played, 121)
        self.assertEqual(self.task.state['index'], 1)
        self.assertFalse(self.session.done)

    async def test_desktop_polling_clears_sync_pending_without_turn_delivery(self):
        from orchestrator.external_player import ExternalPlayer
        desktop = ExternalPlayer(self.session.cfg, self.session.run_dir, self.session, self.session.metrics)
        self.addCleanup(desktop.close_events)
        for key, approve, expected in [(OTHER, True, 'allowed'), (SIDE, False, 'denied')]:
            request = self.session.request_map_entry(**key, reason='test')
            self.session.client.call.side_effect = OSError('outage')
            with self.assertRaises(OSError):
                self.session.resolve_map_entry(request['id'], approve)
            self.assertTrue(self.session.request_map_entry(**key, reason='retry')['sync_pending'])
            self.session.client.call.side_effect = None
            self.session.resolve_map_entry(request['id'], approve)
            self.assertFalse(self.task.unsynced_decisions())
            self.assertEqual(self.session.request_map_entry(**key, reason='poll')['state'], expected)
        self.assertFalse(desktop.note_reminders.has_turn_message())

    async def test_lobby_is_covered_only_after_its_member_syncs(self):
        lobby = self.session.request_map_entry(**OTHER_LOBBY, reason='大厅')
        member = self.session.request_map_entry(**OTHER, reason='投稿图')
        self.session.client.call.side_effect = OSError('sync lost')
        with self.assertRaises(OSError):
            self.session.resolve_map_entry(member['id'], True)
        self.assertIn(OTHER_LOBBY, self.session.client.call.call_args.kwargs['maps'])
        self.assertNotIn(OTHER_LOBBY, self.task.status()['allowed'])
        self.assertNotIn(OTHER, self.task.status()['allowed'])
        self.assertTrue(self.session.request_map_entry(**OTHER_LOBBY, reason='查询')['sync_pending'])
        self.assertFalse(load_json(self.task.path)['grants'])
        self.session.client.call.side_effect = None
        self.session.resolve_map_entry(member['id'], True)
        self.assertIn(OTHER_LOBBY, self.task.status()['allowed'])
        self.assertFalse(self.task.pending_requests())
        with self.assertRaises(ValueError):
            self.session.resolve_map_entry(lobby['id'], False)
        self.assertEqual(len(self.runner.note_reminders.peek()), 1)

    async def test_terminal_recovery_expires_on_return_or_change_of_map(self):
        self.session._commit_map_task(self.observations(live=MAP_B, facts=[fact(1, 'clear', MAP_B)]))
        self.session._commit_map_task(self.observations(live=OTHER))
        old = self.session.request_map_entry(**OTHER, reason='真实越界')
        self.assertEqual((await self.resume_from(self.observations(live=SIDE)))['status'], 'error')
        self.assertFalse(self.task.pending_requests())
        second = self.session.request_map_entry(**SIDE, reason='真实越界')
        self.assertEqual((await self.resume_from(self.observations(live=MAP_B)))['status'], 'submitted')
        self.assertFalse(self.task.pending_requests())
        for row in (old, second):
            reply = await self.action('map_task_entry', json.dumps({'id': row['id'], 'approve': True}))
            self.assertEqual(reply['status'], 'error')
            self.assertNotIn(row['map'], self.task.status()['allowed'])

    async def test_terminal_requests_require_a_scope_fault(self):
        self.session._commit_map_task(self.observations(live=MAP_B, facts=[fact(1, 'clear', MAP_B)]))
        with self.assertRaisesRegex(ValueError, '结算'):
            self.session.request_map_entry(**OTHER, reason='离开')
        self.assertFalse(self.task.pending_requests())
        self.session._commit_map_task(self.observations(live=OTHER))
        request = self.session.request_map_entry(**OTHER, reason='真实越界')
        self.assertEqual(self.task.pending_requests(), [request])
        self.session.resolve_map_entry(request['id'], True)
        self.assertFalse(self.task.pending_requests())
        self.assertIn(Map.read(OTHER), self.task.allowed())

    async def test_last_room_observation_has_the_destination_image(self):
        self.final_room_transition()
        obs, image, _, _ = self.session._auto_advance(self.session.last_obs, '120')
        self.assertTrue(self.session.done)
        self.assertEqual((obs['frame'], image), (121, '121'))

    async def test_cutscene_does_not_confirm_a_dialogue_after_final_room(self):
        self.final_room_transition(story='dialogue')
        self.check_final_cutscene('advance')

    async def test_cutscene_does_not_require_choices_after_final_room(self):
        self.final_room_transition()
        self.check_final_cutscene('choose')

    async def test_cutscene_holds_at_unsynced_final_room_without_confirm(self):
        self.final_room_transition(story='dialogue', fail_sync=True)
        obs, image, info = self.session.cutscene('advance')
        self.assertFalse(info['finished'])
        self.assertEqual((obs['frame'], image, info['auto_frames'], info['frames']), (121, '121', 1, 0))
        self.assertIn('已停止后续推进', info['note'])
        self.assertTrue(self.session._cancel_bridge_step())
        self.assertEqual(sum(c.args[0] == 'step' for c in self.session.client.call.call_args_list), 1)

    async def test_choose_stops_after_movement_enters_final_room(self):
        self.final_room_transition(move_choice=True)
        obs, image, info = self.session.cutscene('choose', 1)
        self.assertTrue(info['finished'])
        self.assertEqual((obs['frame'], image, info['auto_frames'], info['frames']), (121, '121', 0, 1))
        self.assertIn('未发送确认', info['note'])
        steps = [c.kwargs['inputs'] for c in self.session.client.call.call_args_list if c.args[0] == 'step']
        self.assertEqual(steps, [['1,D', '1']])

    def check_final_cutscene(self, action):
        obs, image, info = self.session.cutscene(action)
        self.assertTrue(info['finished'])
        self.assertEqual((obs['frame'], image, info['auto_frames'], info['frames']), (121, '121', 1, 0))
        self.assertIn('未发送', info['note'])
        self.assertEqual(sum(c.args[0] == 'step' for c in self.session.client.call.call_args_list), 1)

    def final_room_transition(self, story=None, *, move_choice=False, fail_sync=False):
        from calibration.formal_run_test import _observation
        self.task = self.session.map_task = MapTask({'goals': [goal('room', MAP_B, room='dest')]},
                                                    CATALOG, self.session.run_dir, 4)
        initial = _observation()
        level = {**initial['level'], **MAP_B, 'room': 'start', 'inCutscene': True, 'completed': False, 'dialogChoices': []}
        before = {**initial, **self.observations(live=level), 'frame': 120, 'saving': False, 'controllable': False,
                  'storyPlaybackState': {'state': 'playing', 'source': 'fixture'}}
        after = {**before, 'frame': 121, 'storyInput': story, 'level': {**level, 'room': 'dest'},
                 'map_task_facts': [fact(1, 'room', MAP_B, 'dest')]}
        if move_choice:
            for index, obs in enumerate((before, after)):
                obs['storyInput'] = 'choice'
                obs['level'].update(dialogChoices=[{'index': i, 'text': str(i)} for i in (0, 1)],
                                    dialogChoiceReady=True, dialogChoiceIndex=index)
        current = before
        def bridge(command, **options):
            nonlocal current
            if command == 'map_task_admission' and fail_sync and options['watermark']:
                raise OSError('test sync failure')
            if command == 'step':
                current = after
                reply = {'obs': current, 'result': {'consumed': 1, 'planned': 30, 'stop': 'map_task_boundary',
                                                     'events': []}}
                self.session._after_step(options, reply)
                return reply
            return {'obs': current, 'image': str(current['frame'])} if command == 'observe' else {}
        self.session.client.call.side_effect = bridge
        self.session.last_obs = before

    async def test_automatic_wait_reports_first_map_boundary_before_advancing_again(self):
        self.task = self.session.map_task = MapTask({'goals': [goal('clear', MAP_B), goal('clear', SIDE)]},
                                                    CATALOG, self.session.run_dir, 4)
        level = {**MAP_B, 'room': 'heart', 'inCutscene': True, 'completed': False}
        before = {**self.observations(live=level), 'frame': 16, 'saving': False,
                  'storyPlaybackState': {'state': 'playing', 'source': 'fixture'}}
        finished = {**before, 'frame': 17, 'level': {**level, 'completed': True},
                    'map_task_facts': [fact(1, 'clear', MAP_B)]}

        def bridge(command, **args):
            if command == 'step':
                return {'obs': finished, 'result': {'consumed': 1, 'planned': 30, 'stop': 'map_task_boundary',
                                                    'events': [{'type': 'complete', 'frame': 17}]}}
            return {'obs': finished}

        self.session.client.call.side_effect = bridge
        obs, _, used, _ = self.session._auto_advance(before, None)
        self.assertEqual(used, 1)
        self.assertEqual(obs['frame'], 17)
        self.assertEqual(sum(c.args[0] == 'step' for c in self.session.client.call.call_args_list), 1)
        self.assertEqual(self.task.state['index'], 1)
        self.assertFalse(self.session.done)

    async def test_map_task_cannot_enable_official_chapter_detour(self):
        self.session.action_policy_supported = 1
        self.session.map_entry_set_supported = True
        self.assertFalse(self.runner._detour_status()['detour_control'])
        self.assertEqual((await self.action('detour', 'on'))['status'], 'error')
        self.assertFalse(self.runner.cfg.allow_detour)
