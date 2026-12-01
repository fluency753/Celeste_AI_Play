"""Start a queued continuation on the desktop that owns a local Codex chat."""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import json
import os
from pathlib import Path
import threading
import uuid

from .codex_rpc import CodexRPC

WINDOWS = os.name == 'nt'
TOOL_ITEMS = {'CommandExecution', 'FileChange', 'McpToolCall', 'DynamicToolCall',
              'WebSearch', 'ImageView', 'ImageGeneration', 'CollabAgentToolCall', 'CollabToolCall'}
RESPONSE_CALLS = {'function_call', 'custom_tool_call'}
TURN_MARKERS = tuple(json.dumps(kind).encode() for kind in (
    *TOOL_ITEMS, *RESPONSE_CALLS, 'tool_search_call', 'web.search', 'task_started', 'task_complete', 'turn_aborted', 'AgentMessage',
    'UserMessage', 'ContextCompaction', 'error'))


async def _settle(operation):
    """Keep an in-flight queue mutation alive until it has a result or times out."""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class TurnLog:
    def __init__(self, path):
        self.path = Path(path)
        self.offset = 0
        self.active = None
        self.terminals = OrderedDict()
        self.inputs = OrderedDict()
        self.tool_turns = OrderedDict()
        self.public_items = deque(maxlen=240)
        self.pending = b''
        self.identity = None
        self.lock = threading.Lock()

    def read(self):
        with self.lock:
            return self._read()

    def status(self, turn):
        with self.lock:
            active = self._read()
            return (active, self.terminals.get(turn), [row[1:] for row in self.public_items if row[0] == turn],
                    turn in self.tool_turns)

    def queued_turn(self, client_id):
        with self.lock:
            self._read()
            return self.inputs.get(client_id)

    @staticmethod
    def _remember(entries, key, value):
        entries[key] = value
        if len(entries) > 32:
            entries.popitem(last=False)

    def _read(self):
        with self.path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            size, identity = stat.st_size, (stat.st_dev, stat.st_ino)
            if (self.identity is not None and self.identity != identity) or self.offset > size:
                raise RuntimeError('桌面会话记录已替换，无法确认当前轮次')
            self.identity = identity
            # Read from the last confirmed offset. On attaching in the middle of
            # a long turn, its start can precede megabytes of tool results.
            stream.seek(self.offset)
            # Read complete records, retaining only a possible unfinished line.
            while chunk := stream.read(256 * 1024):
                self.offset = stream.tell()
                *records, self.pending = (self.pending + chunk).split(b'\n')
                for raw in records:
                    if not any(marker in raw for marker in TURN_MARKERS):
                        continue
                    try:
                        row = json.loads(raw)
                    except (ValueError, UnicodeError):
                        continue
                    # A record of another shape is skipped; it must not stop the controller from following turns.
                    if not isinstance(row, dict) or not isinstance(payload := row.get('payload'), dict):
                        continue
                    if row.get('type') == 'response_item' and self.active:
                        call = payload
                        kind = call.get('type')
                        metadata = call.get('internal_chat_message_metadata_passthrough')
                        metadata = metadata if isinstance(metadata, dict) else {}
                        turn = metadata.get('turn_id') or call.get('turn_id') or self.active
                        if (turn == self.active
                                and (kind == 'tool_search_call'
                                     or kind in RESPONSE_CALLS and isinstance(call.get('call_id'), str))):
                            self._remember(self.tool_turns, self.active, True)
                        continue
                    if row.get('type') != 'event_msg':
                        continue
                    event = payload
                    kind, turn = event.get('type'), event.get('turn_id')
                    if kind == 'task_started':
                        self.active = turn
                    elif kind in {'task_complete', 'turn_aborted'} and self.active in (turn, None):
                        self.active = False
                        if self.terminals.get(turn) != 'error':
                            self._remember(self.terminals, turn, kind)
                    elif kind == 'error' and self.active and turn in (None, self.active) and not event.get('will_retry'):
                        self._remember(self.terminals, self.active, 'error')
                        self.active = False
                    elif kind in {'item_started', 'item_completed'} and turn and isinstance(item := event.get('item'), dict):
                        self._read_item(turn, kind == 'item_completed', item, event)
        return self.active

    def _read_item(self, turn, completed, item, event):
        kind, ident = item.get('type'), item.get('id')
        stamp = event.get('completed_at_ms' if completed else 'started_at_ms')
        wall = stamp / 1000 if isinstance(stamp, (int, float)) else None
        if (kind == 'Extension' and item.get('kind') == 'web.search'
                or kind in TOOL_ITEMS and not (kind == 'CommandExecution' and item.get('source') == 'user_shell')):
            self._remember(self.tool_turns, turn, True)
        if kind == 'ContextCompaction' and ident:
            phase = 'compaction_completed' if completed else 'compaction_started'
            self.public_items.append((turn, phase, ident, None, wall))
        elif completed and kind == 'UserMessage' and item.get('client_id'):
            self._remember(self.inputs, item['client_id'], turn)
        elif completed and kind == 'AgentMessage' and ident and item.get('phase') in {'commentary', 'final_answer'}:
            content = item.get('content')
            text = ''.join(part['text'] for part in (content if isinstance(content, list) else ())
                           if isinstance(part, dict) and part.get('type') == 'Text' and isinstance(part.get('text'), str))
            if text.strip():
                self.public_items.append((turn, 'message', ident, text, wall))


class DesktopWake:
    def __init__(self, thread, workspace, run_dir):
        self.thread, self.workspace = thread, workspace
        self.run_dir = run_dir
        self.turns = None
        self.confirmed_turn = None

    async def request(self, method, **params):
        return await self.rpc.request(method, {'threadId': self.thread, **params}, timeout=8)

    async def start(self, text='继续', *, attach=True, attach_only=False, permitted=lambda: True):
        if not WINDOWS:
            raise RuntimeError('当前桌面唤起入口需要 Windows Codex')
        self.confirmed_turn = None
        self.rpc = CodexRPC(self.run_dir / 'desktop-wake', require_login=False)
        queued_id = client_id = None
        try:
            await asyncio.wait_for(self.rpc.start(), 12)
            thread = (await self.request('thread/read', includeTurns=False))['thread']
            if thread['id'] != self.thread or Path(thread['cwd']).resolve() != self.workspace.resolve() or not thread.get('path'):
                raise RuntimeError('桌面会话的 ID、工作区或日志不匹配，未发出继续指令')
            if self.turns is None:
                self.turns = TurnLog(thread['path'])
            elif self.turns.path != Path(thread['path']):
                raise RuntimeError('桌面会话日志路径已变化')
            if not permitted():
                raise asyncio.CancelledError
            if active := await asyncio.to_thread(self.turns.read):
                if not attach:
                    raise RuntimeError('原桌面会话已启动其他轮次，自动续轮已暂停')
                self.confirmed_turn = active
                return active
            if attach_only:
                raise RuntimeError('桌面原轮次已结束，保持暂停并保留现场')
            if (await self.request('thread/queue/list', limit=1))['data']:
                raise RuntimeError('原桌面会话已有排队输入，请在桌面处理后继续')
            if not permitted():
                raise asyncio.CancelledError
            client_id = str(uuid.uuid4())
            result = await _settle(self.request('thread/queue/add', clientUserMessageId=client_id,
                                                input=[{'type': 'text', 'text': text}]))
            queued_id = result['queuedSubmission']['id']
            head = (await self.request('thread/queue/list', limit=1))['data']
            if head and head[0]['id'] != queued_id:
                raise RuntimeError('桌面队列已变化，未唤起其他排队输入')
            if not permitted():
                raise asyncio.CancelledError
            await asyncio.to_thread(os.startfile, f'codex://threads/wake/{self.thread}')
            async with asyncio.timeout(25):
                while not (active := await asyncio.to_thread(self.turns.queued_turn, client_id)):
                    await asyncio.sleep(.2)
            self.confirmed_turn = active
            return active
        finally:
            await _settle(self._cleanup_queue(queued_id, client_id))

    async def _cleanup_queue(self, queued_id, client_id):
        try:
            if client_id and not queued_id:
                rows = (await self.request('thread/queue/list'))['data']
                queued_id = next((row['id'] for row in rows if row.get('clientUserMessageId') == client_id), None)
            if queued_id:
                await self.request('thread/queue/delete', queuedSubmissionId=queued_id)
        finally:
            await self.rpc.close()

    async def status(self, turn):
        return await asyncio.to_thread(self.turns.status, turn) if self.turns else (None, None, [], False)
