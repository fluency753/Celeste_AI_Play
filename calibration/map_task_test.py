import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.launch_options import build
from orchestrator.map_task import Map, MapTask, validate_task
from orchestrator.run import parse_args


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

    def test_summit_defaults_to_epilogue_but_explicit_skip_keeps_native_route(self):
        self.assertEqual(validate_task({'goals': [goal('clear', SUMMIT)]})['goals'],
                         [goal('clear', SUMMIT), goal('clear', EPILOGUE)])
        task = self.task(goal('clear', SUMMIT), include_epilogue=False)
        self.assertNotIn(Map.read(EPILOGUE), task.allowed())
        self.assertEqual(task.admission()['routes'], [{'source': SUMMIT, 'target': EPILOGUE}])
        self.observe(task, fact(1, 'clear', SUMMIT), live=SUMMIT)
        self.observe(task, fact(2, 'enter', EPILOGUE), live=EPILOGUE)
        self.assertTrue(task.state['completed'])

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
        self.assertEqual(cfg.cutscene_mode, 'agent')
