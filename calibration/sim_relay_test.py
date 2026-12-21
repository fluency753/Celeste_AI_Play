"""Check relay mounts, authoritative counting and replay snapshot identity."""
import base64
import io
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from orchestrator import sim_relay
from orchestrator.config import RunConfig
from orchestrator.snapshot_identity import snapshot_identity
from orchestrator.container import _sim_label, _sim_mount_matches
from orchestrator.playback import read_logs
from orchestrator.workspace_files import show


class SimRelayTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cfg = SimpleNamespace(sim=True, sim_relay=True, sim_dir=Path(directory.name) / 'dist',
                                   workspace_dir=Path(directory.name) / 'workspace', engine='codex')
        self.playback = Mock(enabled=True)
        self.metrics = Mock()
        self.session = SimpleNamespace(cfg=self.cfg, metrics=self.metrics, playback=self.playback,
                                       sim_snapshot_digest='current', sim_snapshot_frame=20,
                                       last_obs={'frame': 20, 'level': {'sid': 'city', 'room': '1'}})

    def test_raw_distribution_is_rejected_if_controller_owns_simulation(self):
        relay_mount = {'Destination': sim_relay.RELAY_PATH, 'Type': 'volume', 'Name': sim_relay.volume(self.cfg), 'RW': True}
        raw = {'Destination': '/sim', 'Type': 'bind', 'Source': str(self.cfg.sim_dir.resolve()), 'RW': False}
        managed = {**raw, 'Source': str(sim_relay.public_dir(self.cfg).resolve())}
        self.assertEqual(_sim_label(self.cfg), 'relay-v1')
        self.assertTrue(_sim_mount_matches(self.cfg, [managed, relay_mount]))
        self.assertFalse(_sim_mount_matches(self.cfg, [raw, relay_mount]))
        self.assertFalse(_sim_mount_matches(self.cfg, [managed]))

    def test_worker_memory_cap_is_lifted_when_the_run_sets_a_host_memory_limit(self):
        # 本次运行告诉了智能体本机内存上限时，由它自己控制内存：代跑模拟容器不再另设 3 GB 上限
        self.assertEqual(sim_relay.memory_limit(self.cfg), ['--memory', '3g'])
        self.cfg.host_memory_limit_gb = 42
        self.assertEqual(sim_relay.memory_limit(self.cfg), [])

    def test_worker_gets_map_data_only_when_present(self):
        # 官方地图数据（sim/maps）只挂给主控的私有模拟进程，用于跨房间推演；没有时照旧只挂发布目录
        self.assertEqual(sim_relay.worker_mounts(self.cfg), ['-v', f'{self.cfg.sim_dir}:/sim:ro'])
        maps = self.cfg.sim_dir.parent / 'maps'
        maps.mkdir(parents=True)
        self.assertEqual(sim_relay.worker_mounts(self.cfg),
                         ['-v', f'{self.cfg.sim_dir}:/sim:ro', '-v', f'{maps}:/maps:ro'])

    def test_failed_start_cleanup_cannot_be_overtaken_by_start(self):
        with patch('orchestrator.sim_relay.find_docker_exe', return_value='docker'):
            relay = sim_relay.SimRelay(self.session)
        entered, release, closing = (threading.Event() for _ in range(3))
        order = []

        def start():
            entered.set()
            release.wait(2)
            order.append('start')

        def close():
            closing.set()
            relay.close()

        with patch.object(relay, '_start', side_effect=start) as launcher, patch.object(
                relay, '_close', side_effect=lambda: order.append('close')):
            starter = threading.Thread(target=relay.start)
            stopper = threading.Thread(target=close)
            starter.start()
            try:
                self.assertTrue(entered.wait(2))
                stopper.start()
                self.assertTrue(closing.wait(2))
                self.assertEqual(order, [])
            finally:
                release.set()
                starter.join(2)
                if stopper.ident is not None:
                    stopper.join(2)
            self.assertEqual(order, ['start', 'close'])
            relay.start()
            launcher.assert_called_once()

    def test_counts_historical_and_current_batches_but_only_replays_current_snapshot(self):
        with patch('orchestrator.sim_relay.find_docker_exe', return_value='docker'), patch('orchestrator.sim_relay.threading.Timer'):
            relay = sim_relay.SimRelay(self.session)
            trace = b'CSL2' + show._pack_record([(2, 3)], 'room', 20)
            second = b'CSL2' + show._pack_record([(5, 6)], 'death', 20)
            first_payload, second_payload = [base64.b64encode(chunk).decode() for chunk in (trace, second)]
            current = {'frame': 20, 'room': '1', 'sid': 'city', 'digest': 'current'}
            events = [
                {'ready': True},
                {'simulated': 250},
                {'simulated': 10, 'start': current, 'replay': first_payload},
                {'simulated': 5, 'start': {**current, 'sid': 'other'}, 'replay': first_payload},
                {'simulated': 9, 'start': current, 'replay': second_payload},
                {'simulated': 6, 'start': current},
            ]
            relay.process = SimpleNamespace(stdout=io.BytesIO(''.join(json.dumps(e) + '\n' for e in events).encode()))
            relay.read()
            relay.flush()
            self.assertTrue(relay.ready.is_set())
            self.playback.collect_relay_preview.assert_called_once_with([trace, second], ('city', '1', 'current'), 25)
            self.metrics.add.assert_called_once_with(sim_calls=5, sim_rollouts=280)
            relay.accept(events[2])
            self.session.last_obs['frame'] += 1
            relay.flush()
            self.playback.collect_relay_preview.assert_called_once()
            self.metrics.add.assert_called_with(sim_calls=1, sim_rollouts=10)
            self.playback.enabled = False
            relay.accept(events[2])
            relay.flush()
            self.playback.collect_relay_preview.assert_called_once()
            self.metrics.add.assert_called_with(sim_calls=1, sim_rollouts=10)


    def test_previews_from_another_room_are_grouped_by_their_origin(self):
        # 同一快照出发、起点在别的房间（检查点）的推演单独成组：一组只画一个房间，交给回放时仍用当前帧的核对键
        with patch('orchestrator.sim_relay.find_docker_exe', return_value='docker'), patch('orchestrator.sim_relay.threading.Timer'):
            relay = sim_relay.SimRelay(self.session)
            here = b'CSL2' + show._pack_record([(2, 3)], 'room', 20)
            there = b'CSL2' + show._pack_record([(400, 3)], 'room', 140)
            current = {'frame': 20, 'room': '1', 'sid': 'city', 'digest': 'current'}
            relay.accept({'simulated': 4, 'start': current, 'replay': base64.b64encode(here).decode()})
            relay.accept({'simulated': 6, 'start': {**current, 'origin': '2'}, 'replay': base64.b64encode(there).decode()})
            relay.accept({'simulated': 3, 'start': {**current, 'origin': '2'}, 'replay': base64.b64encode(there).decode()})
            relay.flush()
            self.playback.collect_relay_preview.assert_called_once_with([there, there], ('city', '1', 'current'), 9)

    def test_saved_copy_of_the_current_scene_replays_until_the_game_advances(self):
        # 智能体存下的同一场景的快照副本：游戏全局帧号与当前快照不同（重开游戏或续跑之后），身份摘要相同，照样回放；
        # 游戏推进之后、主控写好新快照之前（写快照时的帧号已不是游戏当前这一帧）不回放
        with patch('orchestrator.sim_relay.find_docker_exe', return_value='docker'), patch('orchestrator.sim_relay.threading.Timer'):
            relay = sim_relay.SimRelay(self.session)
            trace = b'CSL2' + show._pack_record([(2, 3)], 'room', 5602)
            event = {'simulated': 7, 'start': {'frame': 5602, 'room': '1', 'sid': 'city', 'digest': 'current'},
                     'replay': base64.b64encode(trace).decode()}
            relay.accept(event)
            relay.flush()
            self.playback.collect_relay_preview.assert_called_once_with([trace], ('city', '1', 'current'), 7)
            self.session.last_obs['frame'] += 1
            relay.accept(event)
            relay.flush()
            self.playback.collect_relay_preview.assert_called_once()
            self.metrics.add.assert_called_with(sim_calls=1, sim_rollouts=7)


def load_worker():
    source = Path(__file__).resolve().parents[1] / 'agent-container/sim-relay.py'
    spec = importlib.util.spec_from_file_location('_relay_worker', source)
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    return worker


class RelayWorkerPreviewTests(unittest.TestCase):
    def setUp(self):
        self.worker = load_worker()

    @staticmethod
    def result(end, length, stop='done', events=()):
        return {'ok': True, 'stop': stop, 'events': events,
                'frames': [[i, i * end / length, 0, 'ignored'] for i in range(length + 1)]}

    def test_preview_preserves_first_room_exit_and_ignores_backtracking_as_best(self):
        back = self.result(10, 3, 'room')
        cross = self.result(100, 10, 'death', [[6, 'room_exit', '2'], [7, 'room_enter', '2']])
        slow = self.result(55, 8, 'room')
        tracks = self.worker.room_tracks([back, cross, slow])
        data = self.worker.pack_preview(tracks, 1000, len(show._LOG_MAGIC) + show._LOG_HEAD.size + 24, 1, show, 40)
        index = read_logs([data])
        self.assertEqual(index.npts.tolist(), [7])
        self.assertEqual(index.stop.tolist(), [2])
        self.assertEqual(index.end.tolist(), [[60, 0]])

    def test_preview_stops_at_first_death_when_simulation_runs_through_deaths(self):
        # 死亡不停（--through-deaths）时，死亡动画里的帧只有帧号；轨迹画到死亡那一帧为止，不把重生后的路线连上去
        rows = [[i, float(i), 0.0, 1.0, 0.0, 'Normal', 1, 0] for i in range(6)]
        rows += [[i] for i in range(6, 12)]
        rows += [[i, 100.0 + i, 50.0, 0.0, 0.0, 'IntroRespawn', 1, 1] for i in range(12, 20)]
        dying = {'ok': True, 'stop': 'done', 'events': [[5, 'death', None], [11, 'respawn', None]], 'frames': rows}
        ends_dead = {'ok': True, 'stop': 'done', 'events': [[3, 'death', None]],
                     'frames': [[i, float(i), 0.0] for i in range(4)] + [[i] for i in range(4, 9)]}
        tracks = self.worker.room_tracks([dying, ends_dead])
        data = self.worker.pack_preview(tracks, 1, 1 << 20, 1, show, 40)
        index = read_logs([data])
        self.assertEqual(index.npts.tolist(), [6, 4])
        self.assertEqual(index.stop.tolist(), [1, 1])
        self.assertEqual(index.end.tolist(), [[5, 0], [3, 0]])

    def test_full_batch_fits_and_shared_budget_does_not_change_counts(self):
        start = {'digest': 'current', 'frame': 10}
        budget = [0, 0]
        results = [self.result(i, 12) for i in range(110)]
        data = json.dumps({'results': results}).encode()
        full_bytes = len(show._LOG_MAGIC) + 110 * (show._LOG_HEAD.size + 48)
        with patch.object(self.worker, 'time', SimpleNamespace(monotonic=lambda: 10)):
            events = [self.worker.simulation_event(data, {'batch': []}, start, 'current', threading.Lock(),
                                                   budget, None, full_bytes + 1000, show, 40) for _ in range(3)]
        chunks = [base64.b64decode(event['replay']) for event in events if 'replay' in event]
        self.assertEqual(len(read_logs(chunks[:1])), 110)
        self.assertGreater(len(read_logs(chunks[1:])), 1)
        self.assertLessEqual(sum(map(len, chunks)), full_bytes + 1000)
        self.assertNotIn('replay', events[2])
        self.assertEqual(sum(event['simulated'] for event in events), 330)

    def test_checkpoint_start_is_checked_against_its_base_snapshot(self):
        # 从检查点规划下一个房间：按它所依据的快照核对（与主控写快照时同一份身份摘要），起点取检查点那一帧与所在房间
        base = {'format': 'celeste-sim-state/1', 'frame': 581, 'level': {'room': '1', 'session': {'area': 'city'}},
                'note': '中文', 'x': 1.25}
        controller = snapshot_identity(base)
        checkpoint = json.loads(json.dumps({'format': 'celeste-sim-checkpoint/1', 'frame': 700, 'inputs': ['119,R'],
                                            'base': base}, indent=1))   # 客户端怎么排版都行
        info = {'frame': 700, 'room': '2', 'checkpoint': {'baseFrame': 581, 'frames': 119},
                'player': {'x': 300.5, 'y': -20.0}}
        start = self.worker.snapshot_start(checkpoint, info)
        self.assertEqual((start['sid'], start['room'], start['frame'], start['digest']), ('city', '1', 581, controller))
        self.assertEqual((start['origin'], start['origin_frame'], start['origin_xy']), ('2', 700, (300.5, -20.0)))
        start = self.worker.snapshot_start(json.loads(json.dumps(base)), {'frame': 581, 'room': '1', 'player': {'x': 1, 'y': 2}})
        self.assertEqual((start['room'], start['frame'], start['digest'], start['origin']), ('1', 581, controller, '1'))

    def test_trimmed_batch_replays_a_few_rerun_routes_without_extra_counts(self):
        # rows 精简的回复只有最后一帧：挑几条按原设置补推完整轨迹，只用于回放；智能体得到的回复与计数不变
        def trimmed(end, length, stop='done', events=()):
            return {'ok': True, 'stop': stop, 'events': list(events), 'count': length + 1,
                    'frames': [[length, float(end), 0.0, 0, 0, 'Normal', 1, 1]]}
        results = [trimmed(100, 10, 'room', [[10, 'room', '2']]), trimmed(5, 4, 'death'), trimmed(30, 12)]
        batch = [{'inputs': [f'{n},R'], 'stop_on_room': False, 'rows': 'last', 'track': ['ZipMover'], 'time': True, 'digest': True,
                  'player': True}
                 for n in (10, 4, 12)]
        asked = []
        which = {'10,R': 0, '4,R': 1, '12,R': 2}
        def rerun(candidates):
            asked.append(candidates)
            picked = [results[which[c['inputs'][0]]] for c in candidates]
            return [self.result(r['frames'][0][1], r['count'] - 1, r['stop'], r['events']) for r in picked]
        start = {'digest': 'current', 'frame': 50, 'origin_frame': 120, 'origin_xy': (0.0, 0.0)}
        with patch.object(self.worker, 'time', SimpleNamespace(monotonic=lambda: 10)):
            event = self.worker.simulation_event(json.dumps({'results': results}).encode(), {'batch': batch}, start,
                                                 'current', threading.Lock(), [0, 0], None, 1 << 20, show, 40, rerun=rerun)
        self.assertEqual(event['simulated'], 3)
        self.assertEqual(len(asked), 1)
        self.assertTrue(all(c.keys() == {'inputs', 'stop_on_room'} and c['stop_on_room'] is False for c in asked[0]))
        index = read_logs([base64.b64decode(event['replay'])])
        self.assertEqual(sorted(index.npts.tolist()), [5, 11, 13])
        self.assertEqual(set(index.ends_at().tolist()), {125, 131, 133})   # 从检查点那一帧（origin_frame）起算
        self.assertNotIn('origin_xy', event['start'])
        no_rerun = self.worker.simulation_event(json.dumps({'results': results}).encode(), {'batch': batch}, start,
                                                'current', threading.Lock(), [0, 0], None, 1 << 20, show, 40)
        self.assertNotIn('replay', no_rerun)

    def test_chapter_time_and_state_digest_requests_are_forwarded(self):
        # 章节计时（time）与结束状态摘要（digest）只是回复里的附加字段：代跑通道照常转发、照常计入推演
        self.assertTrue(self.worker.prediction({'inputs': ['3,R'], 'time': True, 'digest': True}))
        self.assertTrue(self.worker.prediction({'batch': [{'inputs': ['3,R'], 'time': True}, {'inputs': ['1'], 'digest': True, 'rows': 'last'}]}))
        self.assertFalse(self.worker.prediction({'inputs': ['3,R'], 'state': '/workspace/other.json'}))

    def test_player_field_requests_are_forwarded(self):
        # 结束时 Madeline 的全部字段（player）也只是回复里的附加字段：照常转发、照常计入推演
        self.assertTrue(self.worker.prediction({'inputs': [], 'player': True}))
        self.assertTrue(self.worker.prediction({'batch': [{'inputs': ['3,R'], 'player': True, 'rows': 'last'}, {'inputs': ['1']}]}))

    def test_through_cutscene_requests_are_forwarded_to_the_simulator(self):
        # 模拟器 serve 认 stop_on_cutscene（移植了的剧情开始不停、照游戏推演）：代跑通道要原样转发，不能回 unsupported
        self.assertTrue(self.worker.prediction({'inputs': ['1'], 'stop_on_cutscene': False}))
        self.assertTrue(self.worker.prediction({'batch': [{'inputs': ['3,R'], 'stop_on_cutscene': False, 'stop_on_death': False,
                                                           'time': True}, {'inputs': ['1']}]}))
        request = {'inputs': ['1'], 'stop_on_cutscene': False}
        reply = {'ok': True, 'stop': 'done', 'detail': None, 'frames': [], 'events': []}
        sent = []
        process = SimpleNamespace(stdin=SimpleNamespace(write=sent.append, flush=lambda: None),
                                  stdout=io.BytesIO(json.dumps(reply).encode() + b'\n'))
        reader = io.BytesIO(json.dumps(request).encode() + b'\n')
        writer = io.BytesIO()
        with patch.object(self.worker.signal, 'alarm', create=True), patch('sys.stdout', io.StringIO()):
            self.worker.simulate(process, reader, writer, threading.Lock(), [0, 0], None, 4096, show, 40)
        self.assertEqual([json.loads(line) for line in sent], [request])
        self.assertEqual(json.loads(writer.getvalue()), reply)

    def test_start_override_and_entity_field_requests_are_forwarded(self):
        # 模拟器 serve 认 set（推演前改写 Madeline 的字段）与 track_fields（逐帧另给实体的内部字段）：代跑通道原样转发，不能回 unsupported
        self.assertTrue(self.worker.prediction({'inputs': ['3,R'], 'set': {'Speed': [300.0, 0.0]}}))
        self.assertTrue(self.worker.prediction({'inputs': ['1'], 'track_fields': {'Seeker': ['Speed', 'State.State']}}))
        self.assertTrue(self.worker.prediction({'batch': [{'inputs': ['3,R'], 'set': {'Position': [40.0, 100.0]}, 'rows': 'last'},
                                                           {'inputs': ['1'], 'track_fields': {'TouchSwitch': ['Switch.Activated']}}]}))
        request = {'inputs': ['1'], 'set': {'Speed': [300.0, 0.0]}, 'track_fields': {'Seeker': ['State.State']}}
        reply = {'ok': True, 'stop': 'done', 'detail': None, 'frames': [], 'events': [], 'tracked': {},
                 'trackedFields': {'Celeste.Seeker': ['State.State']}}
        sent = []
        process = SimpleNamespace(stdin=SimpleNamespace(write=sent.append, flush=lambda: None),
                                  stdout=io.BytesIO(json.dumps(reply).encode() + b'\n'))
        reader = io.BytesIO(json.dumps(request).encode() + b'\n')
        writer = io.BytesIO()
        with patch.object(self.worker.signal, 'alarm', create=True), patch('sys.stdout', io.StringIO()):
            self.worker.simulate(process, reader, writer, threading.Lock(), [0, 0], None, 4096, show, 40)
        self.assertEqual([json.loads(line) for line in sent], [request])
        self.assertEqual(json.loads(writer.getvalue()), reply)

    def test_rewritten_start_is_counted_but_not_replayed(self):
        # 改写过起点（set）的推演不是从游戏当前状态出发：照常计数，但不画进规划回放；补推完整轨迹时也不挑它，且去掉 track_fields
        start = {'digest': 'current', 'frame': 10, 'origin_xy': (0.0, 0.0)}
        full = [self.result(20, 12), self.result(50, 12)]
        batch = [{'inputs': ['12,R'], 'set': {'Speed': [300.0, 0.0]}}, {'inputs': ['12,R']}]
        with patch.object(self.worker, 'time', SimpleNamespace(monotonic=lambda: 10)):
            event = self.worker.simulation_event(json.dumps({'results': full}).encode(), {'batch': batch}, start, 'current',
                                                 threading.Lock(), [0, 0], None, 1 << 20, show, 40)
            single = self.worker.simulation_event(json.dumps(full[0]).encode(), batch[0], start, 'current',
                                                  threading.Lock(), [0, 0], None, 1 << 20, show, 40)
        self.assertEqual(event['simulated'], 2)
        index = read_logs([base64.b64decode(event['replay'])])
        self.assertEqual(index.end.tolist(), [[50, 0]])
        self.assertEqual(single['simulated'], 1)
        self.assertNotIn('replay', single)

        def trimmed(end, length):
            return {'ok': True, 'stop': 'done', 'events': [], 'count': length + 1,
                    'frames': [[length, float(end), 0.0, 0, 0, 'Normal', 1, 1]]}
        results = [trimmed(100, 10), trimmed(30, 12), trimmed(60, 8)]
        batch = [{'inputs': ['10,R'], 'rows': 'last', 'set': {'Speed': [300.0, 0.0]}},
                 {'inputs': ['12,R'], 'rows': 'last', 'track_fields': {'Seeker': ['State.State']}},
                 {'inputs': ['8,R'], 'rows': 'last'}]
        asked = []
        def rerun(candidates):
            asked.extend(candidates)
            return [self.result(int(c['inputs'][0].split(',')[0]) * 5, int(c['inputs'][0].split(',')[0])) for c in candidates]
        with patch.object(self.worker, 'time', SimpleNamespace(monotonic=lambda: 10)):
            event = self.worker.simulation_event(json.dumps({'results': results}).encode(), {'batch': batch}, start, 'current',
                                                 threading.Lock(), [0, 0], None, 1 << 20, show, 40, rerun=rerun)
        self.assertEqual(event['simulated'], 3)
        self.assertEqual(sorted(c['inputs'][0] for c in asked), ['12,R', '8,R'])
        self.assertTrue(all(c.keys() == {'inputs'} for c in asked))

    def test_clock_types_causes_and_rows_end_are_forwarded(self):
        # 模拟器 12-21 新加的可选字段：rows_end、clock、set_clock、entity_types、death_cause，代跑通道原样转发，不能回 unsupported
        self.assertTrue(self.worker.prediction({'inputs': ['3,R'], 'rows': 2, 'rows_end': 5}))
        self.assertTrue(self.worker.prediction({'inputs': ['3,R'], 'clock': True, 'set_clock': {'TimeActive': 1.5}}))
        self.assertTrue(self.worker.prediction({'batch': [{'inputs': ['3,R'], 'entity_types': True, 'death_cause': True},
                                                           {'inputs': ['1'], 'set_clock': {'RawTimeActive': 2.0}, 'rows': 'last'}]}))
        self.assertFalse(self.worker.prediction({'inputs': ['1'], 'clock_shift': 3}))
        request = {'inputs': ['1'], 'clock': True, 'set_clock': {'TimeActive': 1.5}, 'entity_types': True, 'death_cause': True}
        reply = {'ok': True, 'stop': 'done', 'detail': None, 'frames': [], 'events': [],
                 'clock': {'TimeActive': 1.5, 'RawTimeActive': 3.0}, 'entityTypes': [[10, '1', {'Celeste.Player': 1}, {}]],
                 'deathCauses': []}
        sent = []
        process = SimpleNamespace(stdin=SimpleNamespace(write=sent.append, flush=lambda: None),
                                  stdout=io.BytesIO(json.dumps(reply).encode() + b'\n'))
        reader = io.BytesIO(json.dumps(request).encode() + b'\n')
        writer = io.BytesIO()
        with patch.object(self.worker.signal, 'alarm', create=True), patch('sys.stdout', io.StringIO()):
            self.worker.simulate(process, reader, writer, threading.Lock(), [0, 0], None, 4096, show, 40)
        self.assertEqual([json.loads(line) for line in sent], [request])
        self.assertEqual(json.loads(writer.getvalue()), reply)

    def test_rewritten_clock_is_counted_but_not_replayed(self):
        # 改写过关卡时钟（set_clock）的推演与 set 一样不画进规划回放；补推完整轨迹时去掉只改回复的 rows_end、clock、entity_types、death_cause
        start = {'digest': 'current', 'frame': 10, 'origin_xy': (0.0, 0.0)}
        full = [self.result(20, 12), self.result(50, 12)]
        batch = [{'inputs': ['12,R'], 'set_clock': {'TimeActive': 1.0}}, {'inputs': ['12,R'], 'clock': True}]
        with patch.object(self.worker, 'time', SimpleNamespace(monotonic=lambda: 10)):
            event = self.worker.simulation_event(json.dumps({'results': full}).encode(), {'batch': batch}, start, 'current',
                                                 threading.Lock(), [0, 0], None, 1 << 20, show, 40)
        self.assertEqual(event['simulated'], 2)
        index = read_logs([base64.b64decode(event['replay'])])
        self.assertEqual(index.end.tolist(), [[50, 0]])

        def trimmed(end, length):
            return {'ok': True, 'stop': 'done', 'events': [], 'count': length + 1,
                    'frames': [[length, float(end), 0.0, 0, 0, 'Normal', 1, 1]]}
        results = [trimmed(100, 10), trimmed(30, 12), trimmed(60, 8)]
        batch = [{'inputs': ['10,R'], 'rows': 'last', 'set_clock': {'TimeActive': 1.0}},
                 {'inputs': ['12,R'], 'rows': 3, 'rows_end': 6, 'clock': True, 'entity_types': True},
                 {'inputs': ['8,R'], 'rows': 'last', 'death_cause': True}]
        asked = []
        def rerun(candidates):
            asked.extend(candidates)
            return [self.result(int(c['inputs'][0].split(',')[0]) * 5, int(c['inputs'][0].split(',')[0])) for c in candidates]
        with patch.object(self.worker, 'time', SimpleNamespace(monotonic=lambda: 10)):
            event = self.worker.simulation_event(json.dumps({'results': results}).encode(), {'batch': batch}, start, 'current',
                                                 threading.Lock(), [0, 0], None, 1 << 20, show, 40, rerun=rerun)
        self.assertEqual(event['simulated'], 3)
        self.assertEqual(sorted(c['inputs'][0] for c in asked), ['12,R', '8,R'])
        self.assertTrue(all(c.keys() == {'inputs'} for c in asked))

    def test_tree_search_is_forwarded_with_bounded_time_and_counted(self):
        # 服务端树搜索：转发给模拟器（用时上限压到通道超时以内），只按回复的路线条数计数，不画回放
        self.assertIsNone(self.worker.tree_request({'tree': [], 'inputs': []}))
        self.assertIsNone(self.worker.tree_request({'tree': 'x'}))
        self.assertEqual(self.worker.tree_request({'tree': {'keys': ['R'], 'depth': 2}}), {'keys': ['R'], 'depth': 2})
        self.assertEqual(self.worker.tree_request({'tree': {'keys': [''], 'depth': 1, 'max_seconds': 600}})['max_seconds'], 75)
        sent = []
        reply = {'ok': True, 'tree': {'leaves': [], 'stopped': [], 'paths': 37}, 'warnings': []}
        process = SimpleNamespace(stdin=SimpleNamespace(write=sent.append, flush=lambda: None),
                                  stdout=io.BytesIO(json.dumps(reply).encode() + b'\n'))
        reader = io.BytesIO(json.dumps({'tree': {'keys': ['', 'R'], 'depth': 3, 'max_seconds': 300}}).encode() + b'\n')
        writer = io.BytesIO()
        printed = io.StringIO()
        with patch.object(self.worker.signal, 'alarm', create=True), patch('sys.stdout', printed):
            self.worker.simulate(process, reader, writer, threading.Lock(), [0, 0], None, 4096, show, 40)
        self.assertEqual(json.loads(sent[0]), {'tree': {'keys': ['', 'R'], 'depth': 3, 'max_seconds': 75}})
        self.assertEqual(json.loads(writer.getvalue()), reply)
        self.assertEqual(json.loads(printed.getvalue()), {'simulated': 37})

    def test_encoding_error_does_not_drop_simulation_count(self):
        result = self.result(1_000_000_000, 2)
        state = {'digest': 'current', 'frame': 10}
        with patch.object(self.worker.sys, 'stderr', io.StringIO()):
            event = self.worker.simulation_event(json.dumps(result).encode(), {'inputs': []},
                                                 state, 'current', threading.Lock(), [0, 0],
                                                 None, 4096, show, 40)
        self.assertEqual(event, {'simulated': 1, 'start': state})


class RelayClientCliTests(unittest.TestCase):
    """代跑时 /sim/celeste-sim 换成了转发客户端：run 的输出要与原命令行一致，智能体已有的程序照常解析。"""

    def client(self):
        import importlib.util
        source = Path(__file__).resolve().parent.parent / 'orchestrator' / 'workspace_files' / 'sim_relay_client.py'
        spec = importlib.util.spec_from_file_location('_relay_client', source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_run_output_matches_native_cli(self):
        client = self.client()
        out, err = io.StringIO(), io.StringIO()
        client.print_run({'ok': True, 'stop': 'room', 'detail': '6c', 'warnings': ['unknown bit tag lucid'],
                          'frames': [[2312, 2016.9166, -1135, 295, 0, 'Dash', 1, 0], [2313]]}, out, err)
        # 原命令行（celeste-sim run）：表头、逐帧 CSV（没有 Madeline 的帧其余 7 列留空）、stop 带详情
        self.assertEqual(out.getvalue().splitlines(),
                         ['frame,x,y,vx,vy,state,dashes,onGround', '2312,2016.9166,-1135,295,0,Dash,1,0', '2313,,,,,,,'])
        self.assertEqual(err.getvalue().splitlines(), ['warning: unknown bit tag lucid', 'stop: room 6c'])
        err = io.StringIO()
        client.print_run({'ok': True, 'stop': 'done', 'detail': None, 'frames': []}, io.StringIO(), err)
        self.assertEqual(err.getvalue(), 'stop: done\n')

    def test_through_rooms_turns_off_stop_on_room(self):
        client = self.client()
        args = SimpleNamespace(inputs=['12,R'], inputs_file=None, through_rooms=False)
        self.assertEqual(client.run_request(args), {'inputs': ['12,R']})
        args.through_rooms = True
        self.assertEqual(client.run_request(args), {'inputs': ['12,R'], 'stop_on_room': False})
        args.through_deaths = True
        self.assertEqual(client.run_request(args), {'inputs': ['12,R'], 'stop_on_room': False, 'stop_on_death': False})

    def test_through_cutscenes_turns_off_stop_on_cutscene(self):
        # 原命令行 run --through-cutscenes：移植了的剧情开始不停，照游戏推演
        client = self.client()
        args = SimpleNamespace(inputs=['1,P', '1,D,C', '34'], inputs_file=None, through_cutscenes=True)
        self.assertEqual(client.run_request(args), {'inputs': ['1,P', '1,D,C', '34'], 'stop_on_cutscene': False})
        with patch('sys.argv', ['celeste-sim', 'run', '--state', 's.json', '--inputs', '1', '--through-cutscenes']), \
                patch.object(client, 'Relay', side_effect=RuntimeError('stop before connecting')):
            with self.assertRaisesRegex(RuntimeError, 'stop before connecting'):
                client.main()

    def test_serve_passes_start_override_and_entity_fields_through(self):
        # sim.py 的 set_player / sets 与 track_fields 经 serve 发出：客户端逐行原样交给代跑通道，不改写也不丢字段
        client = self.client()
        sent = []

        class FakeRelay:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def request(self, data):
                sent.append(data)
                return b'{"ok":true}\n'
        lines = [json.dumps({'inputs': ['12,R'], 'set': {'Speed': [300.0, 0.0]}}).encode() + b'\n',
                 json.dumps({'batch': [{'inputs': ['1'], 'track_fields': {'Seeker': ['State.State']}}]}).encode() + b'\n']
        stdout = SimpleNamespace(buffer=io.BytesIO())
        with patch.object(client, 'Relay', FakeRelay), patch('sys.argv', ['celeste-sim', 'serve']), \
                patch('sys.stdin', SimpleNamespace(buffer=io.BytesIO(b''.join(lines)))), patch('sys.stdout', stdout):
            client.main()
        self.assertEqual(sent, lines)
        self.assertEqual(stdout.buffer.getvalue().splitlines(), [b'{"ok":true}'] * 2)

    def test_inputs_file_is_accepted_like_native_cli(self):
        client = self.client()
        with TemporaryDirectory() as folder:
            plan = Path(folder) / 'plan.txt'
            plan.write_text('# 注释\n12,R\n\n1,R,J\n', encoding='utf-8')
            args = SimpleNamespace(inputs=['3'], inputs_file=str(plan))
            self.assertEqual(client.plan_of(args), ['3', '12,R', '1,R,J'])
            self.assertEqual(client.plan_of(SimpleNamespace(inputs=None, inputs_file=None)), [])


class SnapshotIdentityTests(unittest.TestCase):
    """主控写快照与代跑通道读入快照两边的身份摘要：重开游戏或续跑后同一场景的快照、智能体存下的副本都对得上。"""

    def setUp(self):
        self.worker = load_worker()

    @staticmethod
    def live():
        return {'format': 'celeste-sim-state/1', 'frame': 551,
                'engine': {'freezeTimer': 0, 'timeRate': 1, 'frameCounter': 162955},
                'level': {'room': '1', 'session': {'area': 'city'}}, 'note': '中文',
                'entities': [{'i': 0, 'type': 'Celeste.Solid', 'u': 1, 'c': [1.25, -3.5]},
                             {'i': 1, 'type': 'Celeste.Player', 'u': 2, 'c': [32.0, 120.75]},
                             {'i': 2, 'type': 'Celeste.Spring', 'data': {'level': 'lvl_1', 'id': 4}}]}

    @staticmethod
    def controller(state):
        """主控写快照（GameSession._write_sim_state）记下的身份摘要与帧号。"""
        from orchestrator.game_session import GameSession
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'workspace' / 'game').mkdir(parents=True)
            session = GameSession.__new__(GameSession)
            session.cfg = RunConfig(agent='a', save='s', model='m', engine='claude', sim=True, pause_limit=False,
                                    sim_relay=True)
            session.workspace, session.run_dir = root / 'workspace', root / 'run'
            session.client = SimpleNamespace(call=Mock(return_value={'state': state}))
            session._write_sim_state()
            written = json.loads((root / 'run' / 'sim_private' / 'relay_snapshot.json').read_text(encoding='utf-8'))
            assert written == session.sim_snapshot_digest
            return session.sim_snapshot_digest, session.sim_snapshot_frame

    def test_saved_copy_from_an_earlier_game_run_matches_the_current_snapshot(self):
        live = self.live()
        digest, frame = self.controller(live)
        self.assertEqual(frame, 551)
        copy = json.loads(json.dumps(live))
        copy['frame'], copy['engine']['frameCounter'] = 5602, 7
        for entity, uid in zip(copy['entities'], (830, 831)):
            entity['u'] = uid
        # 智能体的工具怎么排版都行：换了键序与缩进再读回来
        copy = json.loads(json.dumps(dict(reversed(list(copy.items()))), indent=2, ensure_ascii=False))
        start = self.worker.snapshot_start(copy, {'frame': 5602, 'room': '1', 'player': {'x': 32.0, 'y': 120.75}})
        self.assertEqual((start['sid'], start['room'], start['digest']), ('city', '1', digest))
        checkpoint = {'format': 'celeste-sim-checkpoint/1', 'frame': 5700, 'inputs': ['98,R'], 'base': copy}
        start = self.worker.snapshot_start(checkpoint, {'frame': 5700, 'room': '2', 'checkpoint': {'baseFrame': 5602}})
        self.assertEqual((start['room'], start['digest'], start['origin']), ('1', digest, '2'))

    def test_any_change_to_the_scene_itself_changes_the_identity(self):
        digest, _ = self.controller(self.live())
        changes = {'Madeline 的位置': lambda s: s['entities'][1]['c'].__setitem__(0, 32.5),
                   '冻结计时': lambda s: s['engine'].__setitem__('freezeTimer', 1),
                   '房间': lambda s: s['level'].__setitem__('room', '2'),
                   '实体顺序': lambda s: s['entities'].reverse(),
                   '多出编号': lambda s: s['entities'][2].__setitem__('u', 3)}
        for name, change in changes.items():
            state = self.live()
            change(state)
            with self.subTest(name):
                self.assertNotEqual(self.controller(state)[0], digest)
