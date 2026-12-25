"""Real host commands and production pause controls, with no game connection."""
import asyncio
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from orchestrator.pause_callback import PauseCallback, decode_output, owner, OUTPUT_BYTES
from calibration.token_drift_test import level_obs
from calibration.stiffness_test import StepClient
from orchestrator.agent import ClaudeRunner
from orchestrator.config import RunConfig
from orchestrator.game_session import GameSession
from orchestrator.metrics import Metrics
from orchestrator.server import build_server


def command(script):
    return ('& "' + sys.executable + '" -X utf8 "' + str(script) + '"' if os.name == 'nt'
            else shlex.join([sys.executable, '-X', 'utf8', str(script)]))


class CallbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.script = self.root / 'callback.py'
        self.script.write_text("import json,os\nfrom pathlib import Path\n"
            "e=json.loads(Path(os.environ['CELESTE_PAUSE_EVENT_FILE']).read_text(encoding='utf-8'))\n"
            "print(e['reason'])\n", encoding='utf-8')

    def callback(self, directory=None, previous=None, **kwargs):
        directory = directory or self.root
        directory.mkdir(exist_ok=True)
        c = PauseCallback(command(self.script), directory, previous, **kwargs)
        self.addCleanup(c.close)
        return c

    def rows(self, directory=None):
        return [json.loads(line) for line in ((directory or self.root)/'pause_callbacks.jsonl').read_text(encoding='utf-8').splitlines()]

    def test_payload_is_data_and_one_notification_survives_restart(self):
        c = self.callback()
        reason = '引号"; $(echo injected)\n第二行；不要作为命令执行'
        ident = c.notify(reason, kind='blockage', category='bridge_io', session_id='fixture')
        self.assertIsNone(c.notify('same unresolved pause'))
        c.close()
        result = self.rows()[-1]
        self.assertEqual(result['status'], 'succeeded', result)
        self.assertIn('$(echo injected)', result['output_tail'])
        payload = json.loads((self.root/'pause_callbacks'/f'{ident}.json').read_text(encoding='utf-8'))
        self.assertEqual(payload['reason'], reason)
        self.assertEqual(payload['reason_author'], 'player')   # stop_run text: data for the receiver, not orders
        self.assertNotIn('command', payload)
        next_dir = self.root/'resumed'
        resumed = self.callback(next_dir, self.root)
        self.assertIsNone(resumed.notify('still unresolved'))
        resumed.resumed()
        self.assertIsNotNone(resumed.notify('a new fault'))
        resumed.close()
        self.assertEqual(len(self.rows(next_dir)), 2)

    def test_failure_keeps_bounded_output_without_retry(self):
        self.script.write_text("print('X'*50000)\nraise SystemExit(7)\n", encoding='utf-8')
        c = self.callback()
        c.notify('fault')
        c.close()
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]['status'], 'failed')
        self.assertNotEqual(rows[-1]['returncode'], 0)
        self.assertTrue(rows[-1]['output_truncated'])
        self.assertLessEqual(len(rows[-1]['output_tail'].encode()), OUTPUT_BYTES)

    def test_timeout_is_recorded_and_process_is_reaped(self):
        self.script.write_text('import time\ntime.sleep(60)\n', encoding='utf-8')
        c = self.callback(timeout=.5)
        c.notify('fault')
        c.close()
        self.assertEqual(self.rows()[-1]['status'], 'timed_out')
        self.assertTrue(all(not t.is_alive() for t in c.threads))

    def test_error_reason_is_marked_as_controller_text(self):
        c = self.callback()
        ident = c.notify('桥接调用失败', kind='error', category='token_advance')
        c.close()
        payload = json.loads((self.root/'pause_callbacks'/f'{ident}.json').read_text(encoding='utf-8'))
        self.assertEqual(payload['reason_author'], 'controller')

    def test_finish_runs_once_per_directory_even_with_an_unresolved_pause(self):
        finish = self.root / 'finish.py'
        finish.write_text("import json,os\nfrom pathlib import Path\n"
                          "event=json.loads(Path(os.environ['CELESTE_FINISH_EVENT_FILE']).read_text(encoding='utf-8'))\n"
                          "assert os.environ['CELESTE_FINISH_EVENT_ID'] == event['event_id']\n"
                          "assert event['summary_file'] == str(Path(os.environ['CELESTE_RUN_DIR']) / 'summary.json')\n"
                          "print(event['outcome'])\n", encoding='utf-8')
        c = self.callback(finish_command=command(finish))
        pause = c.notify('existing pause')
        summary = {'stop_reason': '目标达成', 'completed': False, 'custom_goal_reached': True, 'game_released': False,
                   'recording': {'state': 'finished'}}
        self.assertIsNone(c.notify_finished({**summary, 'retained_for_resume': True}))
        self.assertIsNone(c.notify_finished({**summary, 'parked': True}))
        self.assertFalse((self.root / 'finish_callback.json').exists())
        ident = c.notify_finished(summary)
        self.assertIsNotNone(ident)
        self.assertIsNone(c.notify_finished(summary))
        c.close()
        self.assertEqual(c.active, pause)
        reopened = self.callback(finish_command=command(finish))
        self.assertIsNone(reopened.notify_finished(summary))
        event = json.loads((self.root / 'finish_callback.json').read_text(encoding='utf-8'))
        self.assertEqual((event['event_id'], event['outcome'], event['game_released']), (ident, 'completed', False))
        rows = [json.loads(line) for line in (self.root / 'finish_callbacks.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['status'] for row in rows], ['requested', 'succeeded'])
        self.assertIn('completed', rows[-1]['output_tail'])

    def test_main_publishes_finish_after_capture_and_host_resources_are_closed(self):
        from orchestrator import run
        order_file = self.root / 'cleanup.txt'
        order = []

        def cleaned(resource):
            order.append(resource)
            order_file.write_text(' '.join(order), encoding='utf-8')

        def capture_stop(**kwargs):
            cleaned('recorder')
            recorder.started = False
            return {'state': 'finished'}

        def release(call):
            self.assertEqual(call, 'deactivate')
            cleaned('release')

        recorder = SimpleNamespace(started=True, _stop=SimpleNamespace(requested=True),
                                   bind_run=lambda directory: None, stop=capture_stop)
        client = SimpleNamespace(call=release, close=lambda: cleaned('socket'))
        self.script.write_text("import json,os\nfrom pathlib import Path\n"
                               "info=json.loads(Path(os.environ['CELESTE_FINISH_EVENT_FILE']).read_text(encoding='utf-8'))\n"
                               "summary=json.loads(Path(info['summary_file']).read_text(encoding='utf-8'))\n"
                               "assert info['recording_state'] == summary['recording']['state'] == 'finished'\n"
                               "assert info['outcome'] == 'stopped'\n"
                               "assert Path(info['run_dir'], 'cleanup.txt').read_text() == 'recorder release socket hud obs'\n",
                               encoding='utf-8')
        cfg = RunConfig(agent='fixture', save='fixture', model='fixture', recording_mode='continuous',
                        finish_callback_command=command(self.script))
        args = SimpleNamespace(prepared=None, previous=None, record=True, new_recording=False, no_agent=True,
                               keep_obs_open=False, no_hud=True, ffmpeg=None, record_video_args=None,
                               audio_offset_ms=None, record_marker=False)

        async def play(*args):
            return dict(stop_reason='现实时间预算用完', decisions=0, deaths=0, elapsed_s=0, thinking_s=0, tool_s=0,
                        play_game_s=0, auto_game_s=0, completed=False, game_released=True,
                        recording={'state': 'finishing', 'pending': True})

        with patch.object(run, 'parse_args', return_value=(cfg, args)), \
             patch.object(run, 'port_free', return_value=True), \
             patch('orchestrator.bridge_requirements.preflight_bridge', return_value={'chapter_recording': 1}), \
             patch.object(run, 'make_run_dir', return_value=self.root), \
             patch.object(run.run_log, 'attach'), patch.object(run, 'options_from'), \
             patch.object(run, 'Recorder', return_value=recorder, **{'resume_mode.side_effect': run.Recorder.resume_mode}), \
             patch.object(run, 'enter_save'), \
             patch.object(run, 'start_mod_hud', return_value=SimpleNamespace(close=lambda: cleaned('hud'))), \
             patch.object(run, 'ensure_obs', return_value=True), patch.object(run, 'close_obs', side_effect=lambda: cleaned('obs')), \
             patch.object(run, 'run_async', play), patch('tools.bridge_client.BridgeClient', return_value=client):
            self.assertEqual(run.main(), 1)  # Normal budget exhaustion need not have a zero exit code.
        events = [json.loads(line) for line in (self.root / 'finish_callbacks.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(events[-1]['status'], 'succeeded', events[-1])

    def test_finish_reports_recording_failure_independently_of_completed_goal(self):
        self.script.write_text('print("notified")\n', encoding='utf-8')
        c = self.callback(finish_command=command(self.script))
        summary = {'completed': True, 'game_released': True,
                   'recording': {'state': 'finished', 'chapters': [{'pure': {'state': 'failed'}}]}}
        ident = c.notify_finished(summary)
        c.close()
        event = json.loads((self.root / 'finish_callback.json').read_text(encoding='utf-8'))
        self.assertEqual((event['event_id'], event['outcome'], event['completed']), (ident, 'failed', True))
        abandoned = self.root / 'abandoned'
        c = self.callback(abandoned, finish_command=command(self.script))
        ident = c.notify_finished({'recording': {'state': 'abandoned'}})
        c.close()
        event = json.loads((abandoned / 'finish_callback.json').read_text(encoding='utf-8'))
        self.assertEqual((event['event_id'], event['outcome']), (ident, 'failed'))

    def test_finish_can_retry_failed_thread_start_and_runs_if_request_log_write_fails(self):
        self.script.write_text('print("finish notification")\n', encoding='utf-8')
        c = self.callback(finish_command=command(self.script))
        start = threading.Thread.start
        launches = []

        def fail_first_launch(thread):
            launches.append(thread.name)
            if len(launches) == 1:
                raise RuntimeError('thread unavailable')
            start(thread)

        record = c._record

        def without_request_log(channel, event):
            if event['status'] == 'requested':
                raise PermissionError('request log denied')
            record(channel, event)

        with patch.object(c, '_record', side_effect=without_request_log), \
             patch.object(threading.Thread, 'start', fail_first_launch):
            ident = c.notify_finished({'completed': True})
            self.assertIsNotNone(ident)
            c.close()
        self.assertEqual(launches, ['finish-callback', 'finish-callback'])
        self.assertIsNone(self.callback(finish_command=command(self.script)).notify_finished({'completed': True}))
        rows = [json.loads(line) for line in (self.root / 'finish_callbacks.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([(row['event_id'], row['status']) for row in rows if row['status'] == 'succeeded'],
                         [(ident, 'succeeded')])

    def test_console_release_notifies_once_after_retained_run_is_released(self):
        from overlay import console_api
        from orchestrator.recording import Recorder
        self.script.write_text("import json,os\nfrom pathlib import Path\n"
                               "e=json.loads(Path(os.environ['CELESTE_FINISH_EVENT_FILE']).read_text(encoding='utf-8'))\n"
                               "assert Path(e['run_dir'], 'bridge-closed').exists()\n"
                               "assert e['outcome'] == 'stopped' and e['game_released'] and e['recording_state']=='finished'\n",
                               encoding='utf-8')
        (self.root / 'run_state.json').write_text(json.dumps({'finish_callback_command': command(self.script),
                                                            'bridge_port': 47888}), encoding='utf-8')
        summary_path = self.root / 'summary.json'
        summary_path.write_text(json.dumps({'retained_for_resume': True, 'game_released': False,
                                            'game_process_id': 7088}), encoding='utf-8')
        identity = {'process_id': 7088}
        client = SimpleNamespace(call=lambda *args, **kwargs: identity.copy(),
                                 close=lambda: (self.root / 'bridge-closed').touch())
        delivered = threading.Event()
        execute = PauseCallback._execute

        def tracked_execute(*args):
            try:
                self.assertFalse(threading.current_thread().daemon)
                execute(*args)
            finally:
                delivered.set()

        def stop_recording(*args, on_capture_stopped):
            on_capture_stopped()
            return {'state': 'finished'}

        with patch.object(console_api, 'orchestrator_status', return_value={'running': False}), \
             patch.object(console_api, 'latest_run', side_effect=lambda port=None: None if port == 47784 else self.root), \
             patch.object(console_api, 'game_status', return_value={'running': True, 'active': True}), \
             patch('tools.bridge_client.BridgeClient', return_value=client) as bridge, \
             patch.object(PauseCallback, '_execute', tracked_execute), \
             patch.object(Recorder, 'saved_session', side_effect=[{'state': 'recording'}, None]), \
             patch.object(Recorder, 'capture_directory', return_value=self.root), \
             patch.object(Recorder, 'finish_saved', side_effect=stop_recording):
            self.assertTrue(console_api.release(47784)['released'])    # 另一条控制线：和这次运行无关
            self.assertFalse((self.root / 'finish_callback.json').exists())
            identity['process_id'] = 1234
            self.assertTrue(console_api.release()['released'])
            self.assertFalse((self.root / 'finish_callback.json').exists())
            identity['process_id'] = 7088
            responses = []
            request_thread = threading.Thread(target=lambda: responses.append(console_api.release()), daemon=True)
            request_thread.start()
            request_thread.join(10)
            self.assertEqual(responses, [{'released': True}])
            self.assertEqual(bridge.call_args.kwargs['port'], 47888)
            self.assertTrue(console_api.release()['released'])
            self.assertTrue(delivered.wait(10))
        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        self.assertTrue(summary['user_stopped'])
        self.assertFalse(summary['retained_for_resume'])
        rows = [json.loads(line) for line in (self.root / 'finish_callbacks.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['status'] for row in rows], ['requested', 'succeeded'])

    def test_console_release_records_abandoned_capture_and_closed_chapters(self):
        from overlay import console_api
        from orchestrator.recording import Recorder
        state = {'finish_callback_command': command(self.script), 'bridge_port': 47888}
        (self.root / 'run_state.json').write_text(json.dumps(state), encoding='utf-8')
        summary_path = self.root / 'summary.json'
        summary_path.write_text(json.dumps({'retained_for_resume': True, 'game_process_id': 7088,
                                            'recording': {'state': 'retained'}}),
                                encoding='utf-8')
        manifest = self.root / 'session.json'
        saved = {'state': 'recording', 'options': {'dir': str(self.root)}}
        client = SimpleNamespace(call=lambda *args, **kwargs: {'process_id': 7088}, close=lambda: None)
        with patch.object(console_api, 'orchestrator_status', return_value={'running': False}), \
             patch.object(console_api, 'latest_run', return_value=self.root), \
             patch.object(console_api, 'game_status', return_value={'running': True, 'active': True}), \
             patch('tools.bridge_client.BridgeClient', return_value=client), \
             patch.object(Recorder, 'saved_session', return_value=saved), \
             patch.object(Recorder, 'capture_directory', return_value=self.root), \
             patch.object(Recorder, 'finish_saved', side_effect=ConnectionError('stop failed')), \
             patch.object(Recorder, 'finish_closed_offline', return_value=['finished-chapter']), \
             patch.object(PauseCallback, 'notify_finished') as finish:
            self.assertTrue(console_api.release()['released'])
        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        self.assertEqual(summary['recording'], {'state': 'abandoned', 'pending': False,
                                                'closed_chapters_processed': ['finished-chapter']})
        self.assertEqual(json.loads(manifest.read_text(encoding='utf-8'))['state'], 'abandoned')
        finish.assert_called_once_with(summary)

    def test_console_release_preserves_complete_recording_result(self):
        from overlay import console_api
        from orchestrator.recording import Recorder
        state = {'finish_callback_command': command(self.script), 'bridge_port': 47888}
        (self.root / 'run_state.json').write_text(json.dumps(state), encoding='utf-8')
        recording = {'state': 'finished', 'dir': str(self.root), 'pure': {'state': 'failed'}}
        summary_path = self.root / 'summary.json'
        summary_path.write_text(json.dumps({'retained_for_resume': True, 'game_process_id': 7088,
                                            'recording': recording}), encoding='utf-8')
        saved = {'state': 'finished', 'options': {'dir': str(self.root)}}
        (self.root / 'recording.json').write_text('[]', encoding='utf-8')
        client = SimpleNamespace(call=lambda *args, **kwargs: {'process_id': 7088}, close=lambda: None)
        with patch.object(console_api, 'orchestrator_status', return_value={'running': False}), \
             patch.object(console_api, 'latest_run', return_value=self.root), \
             patch.object(console_api, 'game_status', return_value={'running': True, 'active': True}), \
             patch('tools.bridge_client.BridgeClient', return_value=client), \
             patch.object(Recorder, 'saved_session', return_value=saved), \
             patch.object(Recorder, 'capture_directory', return_value=self.root), \
             patch.object(Recorder, 'finish_saved') as stop, \
             patch.object(PauseCallback, 'notify_finished') as finish:
            self.assertTrue(console_api.release()['released'])
        stop.assert_not_called()
        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        self.assertEqual(summary['recording'], recording)
        finish.assert_called_once_with(summary)

    def test_output_mixing_console_code_page_and_utf8_is_readable(self):
        # Windows PowerShell 5.1 writes its own text in the console code page (GBK on Chinese Windows),
        # while native programs it starts usually write UTF-8 straight to the same redirected handle.
        data = '已入队\r\n'.encode('gbk') + 'codex：消息已排队\n'.encode('utf-8') + 'Write-Output 第三行\n'.encode('gbk')
        self.assertEqual(decode_output(data, 'gbk'), '已入队\r\ncodex：消息已排队\nWrite-Output 第三行\n')
        # Only the tail is kept, so the first line can start inside a UTF-8 character.
        tail = '尾部从字符中间开始\n'.encode('utf-8')[1:] + '下一行\n'.encode('utf-8')
        self.assertEqual(decode_output(tail, 'gbk', truncated=True), '部从字符中间开始\n下一行\n')
        self.assertEqual(decode_output(b'\xff\n', 'no-such-codec'), '\ufffd\n')

    def test_disabled_callback_creates_no_files(self):
        c = PauseCallback('', self.root)
        self.assertIsNone(c.notify('fault'))
        c.resumed()
        c.close()
        self.assertEqual(list(self.root.glob('pause_callback*')), [])

    def test_fixture_python_uses_utf8_when_ambient_mode_is_disabled(self):
        self.script.write_text('import sys\nprint(sys.flags.utf8_mode)\n', encoding='utf-8')
        with patch.dict(os.environ, {'PYTHONUTF8':'0'}):
            c = self.callback()
            c.notify('fixture')
            c.close()
        result = self.rows()[-1]
        self.assertEqual(result['status'], 'succeeded', result)
        self.assertEqual(result['output_tail'].strip(), '1')

    def test_fatal_entry_preserves_original_exception_and_finishes_notification(self):
        from orchestrator import run
        cfg = RunConfig(agent='fixture', save='fixture', model='fixture', pause_callback_command=command(self.script))
        cfg._pause_callback = self.callback()
        error = RuntimeError('original failure')
        with patch.object(run, 'parse_args', return_value=(cfg, object())), \
             patch.object(run, '_main', side_effect=error):
            with self.assertRaises(RuntimeError) as raised:
                run.main()
        self.assertIs(raised.exception, error)
        self.assertEqual(self.rows()[-1]['status'], 'succeeded', self.rows()[-1])
        self.assertEqual(self.rows()[0]['outcome'], 'failed')

    def test_launch_configuration_and_explicit_disable(self):
        from orchestrator.launch_options import build, normalize
        base = {'agent':'fixture', 'save':{'name':'fixture'}, 'pause_callback_command':command(self.script),
                'finish_callback_command':command(self.script)}
        args = build(base)
        self.assertEqual(args[args.index('--pause-callback-command')+1], command(self.script))
        self.assertEqual(args[args.index('--finish-callback-command')+1], command(self.script))
        self.assertNotIn('--pause-callback-command', build({**base, 'pause_callback_command':''}))
        self.assertNotIn('--finish-callback-command', build({**base, 'finish_callback_command':''}))
        for value in (None, 'bad\ncommand', 'x'*4001):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize({**base, 'pause_callback_command':value})


class PauseControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        script = self.root/'callback.py'
        script.write_text('print("notified")\n', encoding='utf-8')
        self.cfg = RunConfig(agent='fixture', save='fixture', model='fixture', runtime='host',
            mode='explore', knowledge_profile='explore', sim=False, token_drift=True, pause_callback_command=command(script))
        self.metrics = Metrics(self.root/'metrics.json', 'fixture', 'fixture', 'medium', 600)
        self.session = GameSession(self.cfg, self.root, self.metrics)
        self.session.client = StepClient([], make=level_obs)
        self.session.last_obs = level_obs()
        self.server = build_server(self.session)
        self.runner = ClaudeRunner(self.cfg, self.root, self.session, self.metrics, 'fixture', session_id='fixture')
        self.runner.turn_active = True
        self.runner._interrupt_user = AsyncMock()  # external model interrupt acknowledgement
        for target, value in [('orchestrator.stop_categories.LOCAL_CATEGORIES', self.root/'categories.json'),
                              ('orchestrator.stop_confirmation.PATH', self.root/'confirmation.json')]:
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    async def asyncTearDown(self):
        if self.runner._token_task is not None:
            await self.runner._finish_token_worker()
        owner(self.cfg, self.root).close()
        self.runner.close_events()
        self.session.close()
        self.temp.cleanup()

    async def tool(self, reason):
        result = await self.server.call_tool('stop_run', {'reason': reason})
        return json.loads('\n'.join(getattr(x, 'text', '') for x in result.content).splitlines()[0])

    async def process_control(self, kind, text='', expected='submitted'):
        ident = self.runner.control.enqueue(kind, text)
        task = asyncio.create_task(self.runner._controls())
        try:
            for _ in range(200):
                rows = self.runner.control.snapshot()['actions']
                row = next(x for x in rows if x['id'] == ident)
                if row['status'] in {'submitted', 'error'}:
                    self.assertEqual(row['status'], expected, row)
                    return
                await asyncio.sleep(.01)
            self.fail('control not acknowledged')
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_only_confirmed_blockage_notifies_and_resume_rearms(self):
        reason = '两条路线均未抵达高台，请提示起跳点'
        first = await self.tool('hint：' + reason)
        second = await self.tool(first['confirmation_prefix'] + reason)
        self.assertFalse((self.root/'pause_callbacks.jsonl').exists())
        final = await self.tool(second['confirmation_prefix'] + reason)
        self.assertTrue(final['paused'])
        self.runner._failure_callback('same pause with another symptom', category='token_advance')
        await self.process_control('resume')
        self.runner._agent_pause('a new failure', kind='error', category='fixture')
        c = owner(self.cfg, self.root)
        c.close()
        rows = [json.loads(x) for x in (self.root/'pause_callbacks.jsonl').read_text(encoding='utf-8').splitlines()]
        requests = [x for x in rows if x['status'] == 'requested']
        self.assertEqual([x['kind'] for x in requests], ['blockage', 'error'])
        self.assertEqual(requests[0]['category'], 'hint')

    async def test_user_pause_does_not_notify(self):
        await self.process_control('pause')
        self.assertTrue(self.runner.paused)
        self.assertFalse((self.root/'pause_callbacks.jsonl').exists())

    async def test_recording_fault_notifies_after_pause_is_acknowledged(self):
        await self.process_control('pause', json.dumps({'pause_fault': {'category':'recording','reason':'录制失败'}}))
        self.assertTrue(self.runner.paused)
        owner(self.cfg, self.root).close()
        record = json.loads((self.root/'pause_callbacks.jsonl').read_text(encoding='utf-8').splitlines()[0])
        self.assertEqual((record['kind'], record['category'], record['outcome']), ('error','recording','paused'))

    async def test_recording_pause_with_interrupt_rpc_failure_still_notifies_once(self):
        self.runner._interrupt_user.side_effect = ConnectionError('fixture interrupt failure')
        await self.process_control('pause', json.dumps({'pause_fault': {'category':'recording','reason':'录制失败'}}), expected='error')
        self.assertTrue(self.runner.paused)
        owner(self.cfg, self.root).close()
        rows = [json.loads(x) for x in (self.root/'pause_callbacks.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len([x for x in rows if x['status']=='requested']), 1)
        self.assertEqual(rows[0]['category'], 'recording')

    async def test_token_fault_and_following_agent_report_share_one_notification(self):
        original = self.session.client.call
        def call(cmd, **args):
            if cmd == 'step':
                raise ConnectionError('fixture lost ACK')
            return original(cmd, **args)
        self.session.client.call = call
        self.runner._start_token_worker()
        self.runner._record_output_usage(500, 500)
        for _ in range(200):
            if self.runner.paused:
                break
            await asyncio.sleep(.01)
        self.assertTrue(self.runner.paused)
        self.runner._agent_pause('智能体随后也报告同一故障')
        owner(self.cfg, self.root).close()
        rows = [json.loads(x) for x in (self.root/'pause_callbacks.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len([x for x in rows if x['status']=='requested']), 1)
        self.assertEqual(rows[0]['category'], 'token_advance')


if __name__ == '__main__':
    unittest.main()
