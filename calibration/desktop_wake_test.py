import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from orchestrator.desktop_wake import DesktopWake, TurnLog


THREAD = 'aaaa1111-bbbb-cccc-dddd-eeee2222ffff'


def event(kind, turn='round', **fields):
    return json.dumps({'type': 'event_msg', 'payload': {'type': kind, 'turn_id': turn, **fields}}).encode() + b'\n'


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
        self.assertEqual(tail.status('round')[1], 'turn_aborted')

    def test_attach_finds_active_turn_before_a_large_tool_result(self):
        output = json.dumps({'type': 'response_item', 'payload': {'output': 'x' * (2 * 1024 * 1024)}}).encode()
        with self.log.open('ab') as stream:
            stream.write(event('task_started') + output + b'\n')
        self.assertEqual(TurnLog(self.log).read(), 'round')

    def test_records_of_another_shape_are_skipped(self):
        with self.log.open('ab') as stream:
            stream.write(event('task_started'))
            stream.write(b'[1, 2]\n"text"\n{"type":"event_msg"}\n{"type":"event_msg","payload":"text"}\n')
            stream.write(b'{"type":"response_item","payload":["function_call"]}\n')
            stream.write(b'{"type":"response_item","payload":{"type":"function_call","call_id":"c",'
                         b'"internal_chat_message_metadata_passthrough":"text"}}\n')
            stream.write(event('item_completed', item='CommandExecution'))
            stream.write(event('item_completed', item={'type': 'AgentMessage', 'id': 'note', 'phase': 'commentary',
                                                      'content': 'plain text'}))
            stream.write(event('item_completed', item={'type': 'AgentMessage', 'id': 'shown', 'phase': 'commentary',
                                                      'content': ['part', {'type': 'Text', 'text': '公开'}]}))
            stream.write(event('task_complete'))
        tail = TurnLog(self.log)
        self.assertFalse(tail.read())
        active, terminal, messages, used_tools = tail.status('round')
        self.assertEqual((active, terminal), (False, 'task_complete'))
        self.assertEqual([row[:3] for row in messages], [('message', 'shown', '公开')])
        self.assertTrue(used_tools)        # the well-formed function call still counts

    def test_unrecoverable_error_ends_turn_even_without_completion(self):
        with self.log.open('ab') as stream:
            stream.write(event('task_started') + event('error', will_retry=True))
        tail = TurnLog(self.log)
        self.assertEqual(tail.status('round')[:2], ('round', None))
        with self.log.open('ab') as stream:
            stream.write(event('error'))
        self.assertEqual(tail.status('round')[:2], (False, 'error'))

    async def test_attach_only_never_queues_input_for_idle_thread(self):
        desktop = DesktopWake(THREAD, self.root, self.root)
        request = AsyncMock(return_value={'thread': {'id': THREAD, 'cwd': str(self.root), 'path': str(self.log)}})
        with (patch('orchestrator.desktop_wake.WINDOWS', True),
              patch('orchestrator.desktop_wake.CodexRPC', return_value=AsyncMock()),
              patch.object(desktop, 'request', request)):
            with self.assertRaisesRegex(RuntimeError, '原轮次已结束'):
                await desktop.start(attach_only=True)
        request.assert_awaited_once_with('thread/read', includeTurns=False)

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
                        stream.write(event('task_started', 'unrelated') + event('task_complete', 'unrelated')
                                     + event('task_started')
                                     + event('item_completed', item={'type': 'UserMessage', 'client_id': items[0]['clientUserMessageId']})
                                     + event('task_complete'))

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
                        self.assertEqual(await desktop.status('round'), (False, 'task_complete', [], False))
                self.assertEqual(deleted, ['ours'])

    def test_only_emits_completed_public_messages_for_requested_turn(self):
        with self.log.open('ab') as stream:
            stream.write(event('task_started'))
            stream.write(event('item_completed', completed_at_ms=1000,
                               item={'type': 'AgentMessage', 'phase': 'commentary', 'id': 'public',
                                     'content': [{'type': 'Text', 'text': '状态'}]}))
            stream.write(event('item_completed', item={'type': 'Reasoning', 'id': 'private',
                                                      'content': [{'type': 'Text', 'text': '内部'}]}))
            stream.write(event('item_completed', 'other',
                               item={'type': 'AgentMessage', 'phase': 'final_answer', 'id': 'other',
                                     'content': [{'type': 'Text', 'text': '场外'}]}))
            stream.write(event('item_completed', 'other', item={'type': 'McpToolCall', 'id': 'elsewhere'}))
        tail = TurnLog(self.log)
        self.assertEqual(tail.status('round'), ('round', None, [('message', 'public', '状态', 1.0)], False))
        with self.log.open('ab') as stream:
            stream.write(event('item_completed', item={'type': 'CommandExecution', 'id': 'research'}))
        self.assertTrue(tail.status('round')[3])

    def test_recognizes_desktop_tool_calls_and_scopes_raw_records_to_active_turn(self):
        def response(kind, **fields):
            return json.dumps({'type': 'response_item', 'payload': dict(fields, type=kind)}).encode() + b'\n'

        with self.log.open('ab') as stream:
            stream.write(response('function_call', call_id='outside'))
            stream.write(event('task_started', 'empty'))
            stream.write(response('custom_tool_call_output', call_id='past-call'))
            stream.write(response('function_call', call_id='other',
                                  internal_chat_message_metadata_passthrough={'turn_id': 'another'}))
            stream.write(event('item_started', 'empty', item={'type': 'Extension', 'kind': 'other'}))
            stream.write(event('item_completed', 'empty', item={'type': 'CommandExecution', 'source': 'user_shell'}))
            stream.write(event('task_complete', 'empty'))
            stream.write(event('task_started', 'shell'))
            stream.write(response('custom_tool_call', call_id='exec'))
            stream.write(event('task_complete', 'shell'))
            stream.write(event('task_started', 'discovery'))
            stream.write(response('tool_search_call'))
            stream.write(event('task_complete', 'discovery'))
            stream.write(event('item_completed', 'search', item={'type': 'Extension', 'kind': 'web.search'}))
            stream.write(event('item_completed', 'subagent', item={'type': 'CollabAgentToolCall'}))
        tail = TurnLog(self.log)
        self.assertFalse(tail.status('empty')[3])
        for turn in ('shell', 'discovery', 'search', 'subagent'):
            self.assertTrue(tail.status(turn)[3], turn)

    def test_compaction_lifecycle_uses_only_structured_public_items(self):
        item = {'type': 'ContextCompaction', 'id': 'compact'}
        with self.log.open('ab') as stream:
            stream.write(event('task_started'))
            stream.write(event('item_started', started_at_ms=1000, item=item))
            stream.write(b'{"type":"compacted","payload":{"message":"private history"}}\n')
            stream.write(event('item_completed', completed_at_ms=3000, item=item))
            stream.write(event('item_completed', 'unrelated', item={'type': 'ContextCompaction', 'id': 'other'}))
        self.assertEqual(TurnLog(self.log).status('round'), ('round', None, [
            ('compaction_started', 'compact', None, 1.0), ('compaction_completed', 'compact', None, 3.0)], False))

    async def test_cancellation_during_queue_cleanup_completes_owned_delete(self):
        deleting, release = asyncio.Event(), asyncio.Event()
        queued = []
        permitted = True

        async def request(method, **params):
            nonlocal permitted
            if method == 'thread/read':
                return {'thread': {'id': THREAD, 'cwd': str(self.root), 'path': str(self.log)}}
            if method == 'thread/queue/list':
                return {'data': list(queued)}
            if method == 'thread/queue/add':
                queued.append({'id': 'ours'})
                permitted = False
                return {'queuedSubmission': queued[0]}
            if method == 'thread/queue/delete':
                self.assertEqual(params['queuedSubmissionId'], 'ours')
                deleting.set()
                await release.wait()
                queued.clear()
                return {'deleted': True}
            self.fail(method)

        desktop = DesktopWake(THREAD, self.root, self.root)
        with (patch('orchestrator.desktop_wake.WINDOWS', True),
              patch('orchestrator.desktop_wake.os.startfile', create=True) as wake,
              patch('orchestrator.desktop_wake.CodexRPC', return_value=AsyncMock()),
              patch.object(desktop, 'request', side_effect=request)):
            task = asyncio.create_task(desktop.start(permitted=lambda: permitted))
            await asyncio.wait_for(deleting.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(queued)
        wake.assert_not_called()

    async def test_cancellation_during_queue_add_still_retracts_the_owned_input(self):
        adding, release = asyncio.Event(), asyncio.Event()
        queued = []

        async def request(method, **params):
            if method == 'thread/read':
                return {'thread': {'id': THREAD, 'cwd': str(self.root), 'path': str(self.log)}}
            if method == 'thread/queue/list':
                return {'data': list(queued)}
            if method == 'thread/queue/add':
                adding.set()
                await release.wait()
                queued.append({'id': 'ours', 'clientUserMessageId': params['clientUserMessageId']})
                return {'queuedSubmission': queued[0]}
            if method == 'thread/queue/delete':
                self.assertEqual(params['queuedSubmissionId'], 'ours')
                queued.clear()
                return {'deleted': True}
            self.fail(method)

        desktop = DesktopWake(THREAD, self.root, self.root)
        with (patch('orchestrator.desktop_wake.WINDOWS', True),
              patch('orchestrator.desktop_wake.os.startfile', create=True) as wake,
              patch('orchestrator.desktop_wake.CodexRPC', return_value=AsyncMock()),
              patch.object(desktop, 'request', side_effect=request)):
            task = asyncio.create_task(desktop.start())
            await asyncio.wait_for(adding.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(queued)
        wake.assert_not_called()
