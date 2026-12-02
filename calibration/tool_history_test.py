"""Actual runtime event consumers; no bridge, model or user configuration."""
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch
from http.server import ThreadingHTTPServer
import threading
from urllib.request import urlopen

from overlay.tool_history import BoundedTail, ToolHistory, request_summary, safe_text


class ToolHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.run = self.root/'runs'/'agent'/'one'
        self.run.mkdir(parents=True)
        self.home = self.root/'codex'
        self.sid = '01a177ec-21ce-72c3-aefa-fc55fa4c4a6a'
        self.native = self.home/'sessions'/'2026'/'10'/'26'/('rollout-'+self.sid+'.jsonl')
        self.native.parent.mkdir(parents=True)
        self.append(self.native, {'type': 'session_meta', 'payload': {'id': self.sid, 'cwd': str(self.run/'codex-control')}})
        (self.run/'run_state.json').write_text(json.dumps({'engine': 'codex', 'session_id': self.sid}), encoding='utf-8')
        self.reader = ToolHistory(self.run, self.home)
        self.root_patch = patch('overlay.tool_history.ROOT', self.root)
        self.root_patch.start()

    def tearDown(self):
        self.root_patch.stop()
        self.temp.cleanup()

    def append(self, path, item):
        with path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(item, ensure_ascii=False)+'\n')

    def begin(self, ident, name='celeste_observe', wall=10):
        self.append(self.run/'decision_timing.jsonl', {'event': 'tool_requested', 'tool_id': ident, 'tool': name, 'wall': wall})

    def complete(self, ident, success=True, args=None, name='celeste_observe'):
        self.append(self.native, {'payload': {'type': 'item_completed', 'item': {
            'type': 'DynamicToolCall', 'id': ident, 'tool': name, 'arguments': args or {'detail': 'geometry', 'region': [1, 2, 3, 4]},
            'success': success, 'content_items': [{'type': 'inputText', 'text': '{"frame":12,"returned":3,"matched_total":9}'}]}}})

    def app_event(self, method, item=None, **extra):
        self.append(self.run/'codex_events.jsonl', {'method': method, 'wall': 19,
            'params': {'threadId': self.sid, **({'item': item} if item else {}), **extra}})

    def test_managed_shell_has_one_history_row_with_legacy_or_current_timing_id(self):
        for ident, timed_id in [('current', 'current'), ('legacy', 'native:turn:legacy')]:
            self.begin(timed_id, 'Shell')
            self.append(self.run/'decision_timing.jsonl', {'event': 'tool_completed', 'tool_id': timed_id,
                        'tool_active_s': 1.5, 'wall': 12})
            self.app_event('item/completed', {'id': ident, 'type': 'commandExecution', 'exitCode': 0,
                           'status': 'completed', 'command': 'echo ok'}, turnId='turn')
        rows = self.reader.snapshot()['items']
        self.assertEqual({r['id'] for r in rows}, {'current', 'legacy'})
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row['status'], 'returned')
            self.assertEqual(row['duration_s'], 1.5)
            self.assertEqual(row['parameters']['command'], 'echo ok')

    def test_desktop_history_backfills_only_bound_turns_and_deduplicates_wrappers(self):
        self.run = self.root/'runs'/'agent'/'20261202-034839'
        self.run.mkdir()
        start = datetime.strptime(self.run.name, '%Y%m%d-%H%M%S').timestamp()
        self.native.write_text('', encoding='utf-8')
        self.append(self.native, {'type': 'session_meta', 'payload': {'id': self.sid, 'cwd': str(self.root/'workspaces'/'agent')}})
        self.append(self.run/'run_state.json', {'engine': 'codex', 'agent': 'agent', 'external_player': self.sid})

        def row(offset, kind, *, stream='event_msg', **fields):
            when = datetime.fromtimestamp(start+offset, timezone.utc).isoformat()
            self.append(self.native, {'type': stream, 'timestamp': when, 'payload': {'type': kind, **fields}})

        row(-10, 'task_started', turn_id='attached')
        row(1, 'item_completed', turn_id='attached', item={'type': 'CommandExecution', 'id': 'already-running',
            'duration': {'secs': 5, 'nanos': 0}})
        row(3, 'custom_tool_call', stream='response_item', call_id='wrapper', name='exec', input='PRIVATE_INPUT')
        item = {'type': 'CommandExecution', 'id': 'cmd', 'command': 'PRIVATE_COMMAND',
                'aggregated_output': 'PRIVATE_RESULT', 'exit_code': 0}
        row(4, 'item_started', turn_id='attached', item=item)
        row(5, 'item_completed', turn_id='attached', item=item)
        row(6, 'custom_tool_call_output', stream='response_item', call_id='wrapper', output='PRIVATE_OUTPUT')
        row(7, 'item_completed', turn_id='attached', item={'type': 'AgentMessage', 'id': 'public'})
        row(8, 'task_complete', turn_id='attached')
        row(9, 'task_started', turn_id='unrelated')
        row(10, 'item_completed', turn_id='unrelated', item={'type': 'FileChange', 'id': 'foreign'})
        row(11, 'task_complete', turn_id='unrelated')
        row(12, 'task_started', turn_id='next')
        row(13, 'function_call', stream='response_item', call_id='only-raw', name='read')
        row(14, 'function_call_output', stream='response_item', call_id='only-raw', output='PRIVATE_BODY')
        row(14, 'item_started', turn_id='next', item={'type': 'CommandExecution', 'id': 'interrupted'})
        row(16, 'item_completed', turn_id='next', item={'type': 'CommandExecution', 'id': 'interrupted', 'exit_code': 0})
        row(16, 'item_completed', turn_id='next', item={'type': 'FileChange', 'id': 'while-paused'})
        row(19, 'item_completed', turn_id='next', item={'type': 'McpToolCall', 'id': 'reattached', 'status': 'completed',
            'tool': 'celeste_stop_run', 'arguments': {'command': 'PRIVATE_COMMAND', 'reason': 'PRIVATE_REASON'}})
        row(20, 'error', turn_id='next', will_retry=False)
        row(21, 'function_call', stream='response_item', call_id='after-error', name='private')
        row(22, 'function_call_output', stream='response_item', call_id='after-error', output='PRIVATE_BODY')
        row(25, 'item_completed', turn_id='next', item={'type': 'McpToolCall', 'id': 'after-run'})
        (self.run/'summary.json').write_text('{}', encoding='utf-8')
        os.utime(self.run/'summary.json', (start+24, start+24))

        reader = ToolHistory(self.run, self.home)
        self.assertEqual(reader.snapshot()['items'], [])
        self.append(self.run/'public_events.jsonl', {'id': 'public:public', 'text': 'PRIVATE_MESSAGE'})
        self.append(self.run/'desktop_turns.jsonl', {'thread': 'wrong-thread', 'turn': 'unrelated', 'wall': start+9})
        for phase, offset in [('start', 12), ('stop', 15), ('start', 18)]:
            self.append(self.run/'desktop_turns.jsonl', {'thread': self.sid, 'turn': 'next', 'phase': phase, 'wall': start+offset})
        result = reader.snapshot()
        self.assertEqual([r['id'] for r in result['items']],
                         ['desktop:item:cmd', 'desktop:call:only-raw', 'desktop:item:interrupted', 'desktop:item:reattached'])
        self.assertEqual(result['items'][0]['status'], 'returned')
        self.assertEqual(result['items'][0]['duration_s'], 1)
        self.assertEqual(result['items'][2]['status'], 'interrupted')
        self.assertIsNone(result['items'][2]['result'])
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertEqual(reader.snapshot(), result)

        row(21, 'task_started', turn_id='unrelated-later')
        for index in range(500):
            row(22, 'item_completed', turn_id='unrelated-later', item={'type': 'FileChange', 'id': f'later-{index}'})
        self.assertEqual(reader.snapshot()['items'], result['items'])
        self.assertEqual(ToolHistory(self.run, self.home).snapshot()['items'], result['items'])
        control = self.run/'control.sqlite3'
        control.write_text('temporarily unreadable', encoding='utf-8')
        self.assertEqual(reader.snapshot()['items'], result['items'])
        unverified = ToolHistory(self.run, self.home).snapshot()['items']
        self.assertNotIn('desktop:item:cmd', [row['id'] for row in unverified])
        control.unlink()

        # A queued pause timestamp is earlier than an explicit completed handoff.
        from orchestrator.control import RunControl
        controls = RunControl(self.run)
        with patch('orchestrator.control.time.time', return_value=start):
            first_resume = controls.enqueue('resume')
        controls.mark(first_resume, 'submitted', 'fixture')
        with patch('orchestrator.control.time.time', return_value=start+13.5):
            pause = controls.enqueue('pause')
        controls.mark(pause, 'submitted', 'fixture')
        with patch('orchestrator.control.time.time', return_value=start+18):
            resume = controls.enqueue('resume')
        controls.mark(resume, 'submitted', 'fixture')
        self.assertEqual(reader.snapshot()['items'], result['items'])
        with patch('orchestrator.control.time.time', return_value=start+18):
            controls.heartbeat(paused=False)
        warm = ToolHistory(self.run, self.home)
        with patch('overlay.tool_history.time.time', return_value=start+24):
            self.assertNotIn('desktop:item:reattached', [row['id'] for row in warm.snapshot()['items']])
        with patch('orchestrator.control.time.time', return_value=start+23):
            controls.heartbeat(paused=False)
        with patch('overlay.tool_history.time.time', return_value=start+24):
            self.assertEqual(warm.snapshot()['items'], result['items'])

        replacement = self.native.with_suffix('.old')
        self.native.rename(replacement)
        self.native.write_bytes(replacement.read_bytes())
        row(23, 'task_started', turn_id='next')
        row(23, 'item_completed', turn_id='next', item={'type': 'FileChange', 'id': 'replacement'})
        with patch('overlay.tool_history.time.time', return_value=start+24):
            checked = reader.snapshot()
        self.assertEqual(checked['items'], result['items'])
        self.assertIn('已替换', checked['warning'])

    def test_legacy_pause_noise_does_not_evict_tools_before_the_public_anchor(self):
        from orchestrator.control import RunControl

        run = self.root/'runs'/'agent'/'20261202-034839'
        run.mkdir()
        start = datetime.strptime(run.name, '%Y%m%d-%H%M%S').timestamp()
        self.native.write_text('', encoding='utf-8')
        self.append(self.native, {'type': 'session_meta', 'payload': {'id': self.sid, 'cwd': str(self.root/'workspaces'/'agent')}})
        self.append(run/'run_state.json', {'engine': 'codex', 'agent': 'agent', 'external_player': self.sid})
        self.append(run/'public_events.jsonl', {'id': 'public:legacy-anchor'})
        control = RunControl(run)
        for kind, offset in [('resume', 1), ('pause', 5)]:
            with patch('orchestrator.control.time.time', return_value=start+offset):
                control.mark(control.enqueue(kind), 'submitted', 'fixture')

        def native(offset, kind, **detail):
            stamp = datetime.fromtimestamp(start+offset, timezone.utc).isoformat()
            self.append(self.native, {'type': 'event_msg', 'timestamp': stamp,
                'payload': {'type': kind, 'turn_id': 'resumed', **detail}})

        native(0, 'task_started')
        native(3, 'item_completed', item={'type': 'FileChange', 'id': 'played'})
        for index in range(500):
            native(6, 'item_completed', item={'type': 'FileChange', 'id': f'paused-{index}'})
        native(7, 'item_completed', item={'type': 'AgentMessage', 'id': 'legacy-anchor'})
        self.assertEqual([row['id'] for row in ToolHistory(run, self.home).snapshot()['items']], ['desktop:item:played'])

    def test_run_owned_app_events_show_native_tools_and_safe_dynamic_projection(self):
        self.begin('dynamic', wall=10)
        self.app_event('tool/history', fact={'phase': 'requested', 'id': 'dynamic', 'tool': 'read',
            'text': '读取文件', 'parameters': {'file_path': '/kb/README.md', 'offset': '1'}})
        self.app_event('tool/history', fact={'phase': 'returned', 'id': 'dynamic', 'tool': 'read',
            'success': False, 'result': {'文字字符数': 35}})
        self.app_event('item/completed', {'type': 'dynamicToolCall', 'id': 'dynamic', 'tool': 'read', 'success': False})
        self.app_event('item/started', {'type': 'commandExecution', 'id': 'shell', 'command': 'python task.py',
            'cwd': '/workspace', 'status': 'inProgress'}, startedAtMs=11000)
        self.app_event('item/completed', {'type': 'commandExecution', 'id': 'shell', 'command': 'python task.py',
            'aggregatedOutput': 'PRIVATE_OUTPUT', 'exitCode': 2, 'status': 'completed', 'durationMs': 300}, completedAtMs=11300)
        self.app_event('item/completed', {'type': 'fileChange', 'id': 'edit', 'changes': [
            {'path': '/workspace/notes.md', 'diff': 'PRIVATE_PATCH'}], 'status': 'completed'}, completedAtMs=12000)
        result = self.reader.snapshot()
        self.assertFalse(result['warning'])
        rows = {r['id']: r for r in result['items']}
        self.assertEqual(rows['dynamic']['parameters']['file_path'], '/kb/README.md')
        self.assertEqual(rows['dynamic']['status'], 'failed')
        self.assertEqual(rows['shell']['wall'], 11)
        self.assertEqual(rows['shell']['duration_s'], .3)
        self.assertEqual(rows['shell']['status'], 'failed')
        self.assertEqual(rows['shell']['result']['程序退出码'], 2)
        self.assertEqual(rows['edit']['tool'], 'apply_patch')
        self.assertIn('/workspace/notes.md', rows['edit']['parameters']['path'])
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertEqual(self.reader.snapshot(), result)

    def test_app_events_foreign_thread_and_old_unknown_arguments_are_not_inferred(self):
        self.begin('old', 'celeste_act · private label', 10)
        self.app_event('item/completed', {'type': 'dynamicToolCall', 'id': 'old', 'tool': 'celeste_act', 'success': True})
        self.app_event('item/completed', {'type': 'commandExecution', 'id': 'foreign', 'command': 'PRIVATE'}, threadId='foreign')
        self.append(self.run/'codex_events.jsonl', {'method': 'item/completed', 'params': {'item': {
            'type': 'dynamicToolCall', 'id': 'unowned', 'tool': 'celeste_act', 'success': True}}})
        rows = self.reader.snapshot()['items']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'returned')
        self.assertIsNone(rows[0]['parameters'])
        self.assertIsNone(rows[0]['result'])

    def test_native_shell_history_shows_decoded_and_redacted_command(self):
        original = "printf '%s\\n' 'hello world' | head -1\nprogram --password 'sample secret'"
        encoded = base64.b64encode(original.encode()).decode()
        wrapper = '/usr/bin/python3 /usr/local/lib/celeste/codex-shell.py --seconds 120 --command-base64 '
        command = '/bin/bash -c ' + shlex.quote(wrapper + encoded)
        for method in ('item/started', 'item/completed'):
            self.app_event(method, {'type': 'commandExecution', 'id': 'shell', 'command': command,
                                    'cwd': '/workspace', 'exitCode': 0})
        self.app_event('item/completed', {'type': 'commandExecution', 'id': 'malformed', 'command': wrapper + 'A==='})
        unwrapped = "printf '%s' " + shlex.quote(wrapper + encoded)
        self.app_event('item/completed', {'type': 'commandExecution', 'id': 'literal', 'command': unwrapped})
        split = command.replace(' --command-base64 ', '\n--command-base64 ')
        self.app_event('item/completed', {'type': 'commandExecution', 'id': 'split', 'command': split})
        rows = {row['id']: row for row in self.reader.snapshot()['items']}
        self.assertEqual(rows['shell']['parameters'], {'command': original.replace("'sample secret'", '[隐藏]'),
                                                       'cwd': '/workspace', 'timeout_s': '120'})
        self.assertIn("printf '%s\\n' 'hello world' | head -1", rows['shell']['text'])
        self.assertNotIn('sample secret', rows['shell']['text'])
        self.assertEqual(rows['malformed']['parameters']['command'], '[原始命令无法还原]')
        self.assertEqual(rows['literal']['parameters']['command'], unwrapped)
        self.assertEqual(rows['split']['parameters']['command'], split)

    def test_shell_redaction_consumes_quoted_and_escaped_credential_values(self):
        for option, prefix in ((r'--password "example\" secret"', '--password '),
                               (r'--api-key value\ continued', '--api-key '),
                               (r"--access-token 'first'\''second'", '--access-token '),
                               ('--password example,secret', '--password '),
                               (r'PASSWORD="example\" secret"', 'PASSWORD=')):
            with self.subTest(option=option):
                self.assertEqual(safe_text(f'program {option} --next value'),
                                 f'program {prefix}[隐藏] --next value')

    def test_delivery_before_call_and_replays_do_not_invent_receipt_or_duplicate_images(self):
        path = self.run/'tool_deliveries.jsonl'
        (self.run/'codex_events.jsonl').touch()
        for phase in ('sending', 'queued'):
            self.append(path, {'thread': self.sid, 'event': phase, 'receipt': 'r', 'call_id': 'read', 'images': 1})
        self.reader.snapshot()
        self.app_event('tool/history', fact={'phase': 'requested', 'id': 'read', 'tool': 'read', 'text': 'read', 'parameters': {}})
        item = self.reader.snapshot()['items'][0]
        self.assertEqual(item['attached_images'], 1)
        self.assertEqual(item['attachment_status'], 'queued')
        self.append(path, {'thread': self.sid, 'event': 'recorded', 'receipt': 'r'})
        self.append(path, {'thread': self.sid, 'event': 'queued', 'receipt': 'r'})
        item = self.reader.snapshot()['items'][0]
        self.assertEqual(item['attachment_status'], 'recorded')
        original = path.read_bytes(); path.write_bytes(b''); self.reader.snapshot(); path.write_bytes(original)
        self.assertEqual(self.reader.snapshot()['items'][0], item)

    def test_app_waits_for_timing_backlog_and_tolerates_malformed_native_changes(self):
        self.begin('old')
        self.begin('second', wall=11)
        self.reader.timing.budget = 180
        self.append(self.run/'codex_events.jsonl', {'method': 'item/completed', 'params': {'item': {
            'type': 'dynamicToolCall', 'id': 'second', 'tool': 'celeste_act', 'success': True}}})
        self.app_event('item/completed', {'type': 'fileChange', 'id': 'edit', 'changes': None, 'status': 'completed'})
        self.app_event('item/completed', {'type': {}, 'id': 'invalid'})
        for _ in range(10):
            result = self.reader.snapshot()
            if not result['loading']: break
        rows = {r['id']: r for r in result['items']}
        self.assertEqual(rows['second']['status'], 'returned')
        self.assertEqual(rows['edit']['status'], 'returned')
        self.assertNotIn('invalid', rows)

    def test_dynamic_item_without_success_does_not_erase_real_return_fact(self):
        self.app_event('tool/history', fact={'phase': 'returned', 'id': 'read', 'tool': 'read',
            'success': False, 'result': {'文字字符数': 5}})
        self.app_event('item/completed', {'type': 'dynamicToolCall', 'id': 'read', 'tool': 'read', 'status': 'completed'})
        self.assertEqual(self.reader.snapshot()['items'][0]['status'], 'failed')

    def test_native_completion_then_late_started_does_not_regress_status(self):
        self.app_event('item/completed', {'type': 'fileChange', 'id': 'edit', 'changes': [], 'status': 'completed'}, completedAtMs=12000)
        self.reader.snapshot()
        self.app_event('item/started', {'type': 'fileChange', 'id': 'edit', 'changes': [], 'status': 'inProgress'}, startedAtMs=11000)
        row = self.reader.snapshot()['items'][0]
        self.assertEqual(row['status'], 'returned')
        self.assertEqual(row['wall'], 11)

    def test_codex_scope_parameters_actual_result_and_separate_image_attachment(self):
        self.begin('mine')
        self.complete('unrelated')  # Same conversation reused by another run: not owned here.
        self.complete('mine')
        self.append(self.native, {'timestamp': 't1', 'payload': {'type': 'message', 'role': 'user', 'content': [
            {'type': 'input_text', 'text': '（应用观测附件；属于本次工具结果，不是新任务）'+json.dumps({'call_id': 'mine'})},
            {'type': 'input_image', 'image_url': 'data:image/png;base64,PRIVATE'}]}})
        result = self.reader.snapshot()
        self.assertEqual(len(result['items']), 1)
        item = result['items'][0]
        self.assertEqual(item['status'], 'returned')
        self.assertEqual(item['text'], '区域碰撞精查')
        self.assertEqual(item['parameters']['region'], '[1, 2, 3, 4]')
        self.assertEqual(item['result']['本页对象数'], '3')
        self.assertEqual(item['attached_images'], 1)
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertEqual(self.reader.snapshot(), result)
        self.assertEqual(ToolHistory(self.run, self.home).snapshot(), result)

    def test_legacy_rollout_fills_gaps_even_when_old_app_log_exists(self):
        self.begin('legacy')
        self.app_event('item/completed', {'type': 'dynamicToolCall', 'id': 'legacy',
            'tool': 'celeste_observe', 'success': True})
        self.complete('legacy')
        row = self.reader.snapshot()['items'][0]
        self.assertEqual(row['parameters']['detail'], 'geometry')
        self.assertEqual(row['result']['本页对象数'], '3')

    def test_timing_end_is_not_success_and_late_duplicate_begin_does_not_regress(self):
        self.begin('one')
        self.append(self.run/'decision_timing.jsonl', {'event': 'tool_completed', 'tool_id': 'one', 'tool_active_s': .4})
        self.assertEqual(self.reader.snapshot()['items'][0]['status'], 'unknown')
        self.complete('one', success=False)
        self.begin('one', wall=20)
        row = self.reader.snapshot()['items'][0]
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['wall'], 10)
        self.assertEqual(row['duration_s'], .4)

    def test_pending_tool_turn_end_is_interrupted_not_paused_or_success(self):
        self.begin('one')
        self.assertEqual(self.reader.snapshot()['items'][0]['status'], 'running')
        self.append(self.run/'decision_timing.jsonl', {'event': 'turn_ended', 'pending_tools': ['one']})
        self.assertEqual(self.reader.snapshot()['items'][0]['status'], 'interrupted')

    def test_claude_begin_and_result_use_same_safe_projection(self):
        (self.run/'run_state.json').write_text('{"engine":"claude"}', encoding='utf-8')
        self.begin('claude', 'Read')
        events = self.run/'agent_events.jsonl'
        self.append(events, {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'claude', 'name': 'Read',
                     'input': {'file_path': '/workspace/game/latest_obs.json', 'offset': 1, 'limit': 20}}]}})
        self.assertEqual(self.reader.snapshot()['items'][0]['status'], 'running')
        self.append(events, {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'claude',
                     'is_error': True, 'content': 'private error body'}]}})
        row = self.reader.snapshot()['items'][0]
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['parameters']['file_path'], '/workspace/game/latest_obs.json')
        self.assertNotIn('private error body', json.dumps(row))

    def test_rejects_rollout_with_wrong_session_or_foreign_cwd(self):
        self.begin('one')
        self.native.write_text(json.dumps({'payload': {'id': self.sid, 'cwd': str(self.root/'foreign')}})+'\n', encoding='utf-8')
        self.complete('one')
        result = self.reader.snapshot()
        self.assertIsNone(result['items'][0]['parameters'])
        self.assertTrue(result['warning'])

    def test_long_line_is_discarded_bounded_partial_waits_and_truncate_recovers(self):
        path = self.root/'tail.jsonl'
        path.write_bytes(b'x'*200+b'\n'+b'{"ok":1}\n'+b'{"partial":')
        tail = BoundedTail(path, budget=31, line_limit=80)
        rows = []
        for _ in range(20):
            rows += tail.read()
            if not tail.loading: break
        self.assertEqual(rows, [{'ok': 1}])
        self.assertEqual(tail.skipped, 1)
        self.assertLessEqual(len(tail.pending), 80)
        with path.open('ab') as stream: stream.write(b'2}\n')
        self.assertEqual(tail.read(), [{'partial': 2}])
        path.write_text('{"new":3}\n', encoding='utf-8')
        self.assertEqual(tail.read(), [{'new': 3}])

    def test_parameters_do_not_expose_write_content_or_unbounded_secrets(self):
        label, params = request_summary('celeste_write', {'path': '/workspace/a', 'content': 'PRIVATE'})
        self.assertNotIn('PRIVATE', json.dumps(params))
        self.assertEqual(params['写入字符数'], 7)
        value = safe_text('Authorization: Bearer TOPSECRET password="two secrets" '+('a'*300))
        self.assertNotIn('TOPSECRET', value)
        self.assertNotIn('two secrets', value)
        self.assertNotIn('a'*200, value)

    def test_invalid_observation_detail_remains_visible_without_crashing(self):
        for detail in (['geometry'], {'detail': 'geometry'}, None):
            label, params = request_summary('celeste_observe', {'detail': detail})
            self.assertIn('参数异常', label)
            self.assertIn('detail', params)

    def test_parallel_tools_remain_separate_and_no_args_are_inferred_from_label(self):
        self.begin('one', 'celeste_bash · agent says checked collision', 10)
        self.begin('two', 'celeste_read · /workspace/notes.md', 11)
        result = self.reader.snapshot()['items']
        self.assertEqual(len(result), 2)
        self.assertTrue(all(r['parameters'] is None for r in result))
        self.complete('two', args={'path': '/workspace/notes.md'}, name='celeste_read')
        self.assertEqual(self.reader.snapshot()['items'][0]['status'], 'running')

    def test_late_completion_after_eviction_is_safe_and_id_caches_are_bounded(self):
        for n in range(4200):
            self.begin(str(n), wall=n+1)
        self.reader.snapshot()
        self.assertLessEqual(len(self.reader.rows), 240)
        self.assertLessEqual(len(self.reader.owned), 4096)
        self.append(self.run/'decision_timing.jsonl', {'event': 'tool_completed', 'tool_id': '500', 'tool_active_s': 12})
        self.assertEqual(len(self.reader.snapshot()['items']), 50)

    def test_attachment_replay_after_file_truncate_does_not_double_count(self):
        self.begin('mine')
        self.complete('mine')
        self.append(self.native, {'timestamp': 'stable', 'payload': {'type': 'message', 'role': 'user', 'content': [
            {'type': 'input_text', 'text': '（应用观测附件；属于本次工具结果，不是新任务）'+json.dumps({'call_id': 'mine'})},
            {'type': 'input_image', 'image_url': 'data:image/png;base64,PRIVATE'}]}})
        self.assertEqual(self.reader.snapshot()['items'][0]['attached_images'], 1)

        saved = self.native.read_bytes()
        self.native.write_bytes(b'')
        self.reader.snapshot()
        self.native.write_bytes(saved)
        self.assertEqual(self.reader.snapshot()['items'][0]['attached_images'], 1)

    def test_http_tools_endpoint_consumes_claude_events_without_touching_game(self):
        from overlay.server import make_handler
        (self.run/'run_state.json').write_text('{"engine":"claude"}', encoding='utf-8')
        self.begin('read', 'Read')
        self.append(self.run/'agent_events.jsonl', {'message': {'content': [{'type': 'tool_use', 'id': 'read',
            'name': 'Read', 'input': {'file_path': '/workspace/game/collision.json', 'limit': 8}}]}})
        with patch('overlay.server.current_run', return_value=self.run):
            server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(None))
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                with urlopen('http://127.0.0.1:'+str(server.server_port)+'/hud/tools') as response:
                    data = json.load(response)
                self.assertEqual(data['run'], str(self.run))
                self.assertEqual(data['items'][0]['parameters']['file_path'], '/workspace/game/collision.json')
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_malformed_timing_lines_do_not_break_the_batch(self):
        self.begin('one')
        self.append(self.run/'decision_timing.jsonl', {'event': 'turn_ended', 'pending_tools': 5})
        self.append(self.run/'decision_timing.jsonl', {'event': 'tool_completed', 'tool_id': {'bad': 1}})
        self.begin('two', wall=11)
        items = self.reader.snapshot()['items']
        self.assertEqual([item['id'] for item in items], ['one', 'two'])

    def test_rows_without_time_keep_reading_order(self):
        reader = ToolHistory(self.run, self.home)
        for ident in ('toolu_zzz', 'toolu_aaa', 'toolu_mmm'):
            reader._row(ident, 'Read')
        ordered = sorted(reader.rows.values(), key=lambda row: (row['wall'], row.get('seq', 0), row['id']))
        self.assertEqual([row['id'] for row in ordered], ['toolu_zzz', 'toolu_aaa', 'toolu_mmm'])

    def test_tools_endpoint_is_readable_only_from_local_pages(self):
        from urllib.request import Request
        from overlay.server import make_handler
        (self.run/'run_state.json').write_text('{"engine":"claude"}', encoding='utf-8')
        with patch('overlay.server.current_run', return_value=self.run):
            server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(None))
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                url = 'http://127.0.0.1:'+str(server.server_port)+'/hud/tools'
                with urlopen(Request(url, headers={'Origin': 'https://example.com'})) as response:
                    self.assertIsNone(response.headers.get('Access-Control-Allow-Origin'))
                with urlopen(Request(url, headers={'Origin': 'http://127.0.0.1:47790'})) as response:
                    self.assertEqual(response.headers.get('Access-Control-Allow-Origin'), 'http://127.0.0.1:47790')
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == '__main__':
    unittest.main()
