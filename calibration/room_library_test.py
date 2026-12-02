"""离线房间库导出工具：章节写法、逐房载入后写出的观测与起始状态、停不到目标房间时的记录。桥接用替身，不连游戏。"""
import json
import tempfile
import unittest
from pathlib import Path

from tools import export_room_library as library


class FakeBridge:
    def __init__(self, stuck=()):
        self.room, self.pending, self.calls, self.stuck = 'start', None, [], set(stuck)

    def brief(self):
        return {'scene': 'Level', 'controllable': True, 'level': {'room': self.room}}

    def call(self, cmd, **args):
        self.calls.append((cmd, args))
        if cmd == 'load_room':
            self.pending = args['room']
            return {'room': args['room']}
        if cmd == 'step':
            if self.pending is not None:
                self.room = self.pending if self.pending not in self.stuck else 'elsewhere'
                self.pending = None
            return {'obs': self.brief()}
        if cmd == 'observe':
            if args.get('scope') == 'room':
                return {'obs': {**self.brief(), 'frame': 7, 'tiles': {'scope': 'view', 'rows': ['#']}, 'player': {'x': 1.5, 'y': 2.0}, 'entities': []}}
            return {'obs': self.brief()}
        if cmd == 'sim_state':
            return {'state': {'frame': 7, 'room': self.room, 'margin': args['margin']}}
        raise AssertionError(cmd)


class RoomLibraryTests(unittest.TestCase):
    def test_chapter_tokens(self):
        self.assertEqual(library.parse_chapters('1a, 1B,9c,10,1A'), [(1, 'A'), (1, 'B'), (9, 'C'), (10, 'A')])
        everything = library.parse_chapters('all')
        self.assertIn((0, 'A'), everything)
        self.assertNotIn((0, 'B'), everything)
        self.assertNotIn((10, 'B'), everything)
        self.assertEqual(len(everything), 11 + 8 * 2)
        for bad in ('0B', '11', 'xA', '10C'):
            with self.subTest(token=bad), self.assertRaises(ValueError):
                library.parse_chapters(bad)

    def test_room_is_exported_in_workspace_format_with_its_start_state(self):
        bridge = FakeBridge()
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            row = library.export_room(bridge, folder, 3, 'B', {'name': '00'}, 60, False)
            self.assertTrue(row['exported'])
            self.assertEqual(row['spawn'], [1.5, 2.0])
            self.assertIn(('load_room', {'room': '00', 'chapter': 3, 'mode': 1}), bridge.calls)
            saved = json.loads((folder / '00.obs.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['obs']['level']['room'], '00')
            self.assertEqual(saved['snapshot']['kind'], 'room_library')
            self.assertEqual(json.loads((folder / '00.sim.json').read_text(encoding='utf-8'))['margin'], 4)
            again = library.export_room(bridge, folder, 3, 'B', {'name': '00'}, 60, False)
            self.assertTrue(again['skipped'])
            self.assertEqual(sum(1 for cmd, _ in bridge.calls if cmd == 'load_room'), 1)

    def test_room_that_does_not_settle_is_recorded_not_written(self):
        bridge = FakeBridge(stuck={'cut'})
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            row = library.export_room(bridge, folder, 2, 'A', {'name': 'cut'}, 60, False)
            self.assertFalse(row['exported'])
            self.assertEqual(row['loaded_room'], 'elsewhere')
            self.assertEqual(list(folder.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
