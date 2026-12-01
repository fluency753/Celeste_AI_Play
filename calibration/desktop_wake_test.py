import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from orchestrator.desktop_wake import DesktopWake, TurnLog


THREAD = 'aaaa1111-bbbb-cccc-dddd-eeee2222ffff'


def event(kind, turn='round'):
    return json.dumps({'type': 'event_msg', 'payload': {'type': kind, 'turn_id': turn}}).encode() + b'\n'


class DesktopWakeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.log = self.root / 'thread.jsonl'
        self.log.write_bytes(event('task_complete', 'old'))

    def test_turn_log_keeps_partial_lines_and_matches_terminal_id(self):
        tail = TurnLog(self.log)
        self.assertFalse(tail.read())
        with self.log.open('ab') as stream:
            stream.write(event('task_started')[:-1])
        self.assertFalse(tail.read())
        with self.log.open('ab') as stream:
            stream.write(b'\n' + event('task_complete', 'other'))
        self.assertEqual(tail.read(), 'round')
        with self.log.open('ab') as stream:
            stream.write(event('turn_aborted'))
        self.assertFalse(tail.read())

    def test_attach_finds_active_turn_before_a_large_tool_result(self):
        output = json.dumps({'type': 'response_item', 'payload': {'output': 'x' * (2 * 1024 * 1024)}}).encode()
        with self.log.open('ab') as stream:
            stream.write(event('task_started') + output + b'\n')
        self.assertEqual(TurnLog(self.log).read(), 'round')

    async def test_wake_uses_bound_thread_and_removes_only_its_own_item(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                self.log.write_bytes(event('task_complete', 'old'))
                items = []
                deleted = []

                async def request(method, **params):
                    if method == 'thread/read':
                        return {'thread': {'id': THREAD, 'cwd': str(self.root), 'path': str(self.log)}}
                    if method == 'thread/queue/list':
                        return {'data': list(items)}
                    if method == 'thread/queue/add':
                        self.assertEqual(params['input'], [{'type': 'text', 'text': '继续'}])
                        items.append({'id': 'ours', 'clientUserMessageId': params['clientUserMessageId']})
                        if fail:
                            items.append({'id': 'someone-else'})
                            raise TimeoutError('lost enqueue acknowledgement')
                        return {'queuedSubmission': items[0]}
                    if method == 'thread/queue/delete':
                        deleted.append(params['queuedSubmissionId'])
                        return {'deleted': True}
                    self.fail(method)

                def wake(uri):
                    self.assertEqual(uri, f'codex://threads/wake/{THREAD}')
                    with self.log.open('ab') as stream:
                        stream.write(event('task_started'))

                desktop = DesktopWake(THREAD, self.root, self.root)
                with (patch('orchestrator.desktop_wake.WINDOWS', True),
                      patch('orchestrator.desktop_wake.os.startfile', wake, create=True),
                      patch('orchestrator.desktop_wake.CodexRPC', return_value=AsyncMock()),
                      patch.object(desktop, 'request', side_effect=request)):
                    if fail:
                        with self.assertRaises(TimeoutError):
                            await desktop.start()
                    else:
                        self.assertEqual(await desktop.start(), 'round')
                self.assertEqual(deleted, ['ours'])
