"""Start a queued continuation on the desktop that owns a local Codex chat."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import threading
import uuid

from .codex_rpc import CodexRPC

WINDOWS = os.name == 'nt'


class TurnLog:
    def __init__(self, path):
        self.path = Path(path)
        self.offset = 0
        self.active = None
        self.pending = b''
        self.identity = None
        self.lock = threading.Lock()

    def read(self):
        with self.lock:
            return self._read()

    def _read(self):
        with self.path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            size, identity = stat.st_size, (stat.st_dev, stat.st_ino)
            if (self.identity is not None and self.identity != identity) or self.offset > size:
                raise RuntimeError('桌面会话记录已替换，无法确认当前轮次')
            self.identity = identity
            if self.offset == 0 and size > 1024 * 1024:
                stream.seek(size - 1024 * 1024)
                stream.readline()
            else:
                stream.seek(self.offset)
            # Read complete records, retaining only a possible unfinished line.
            while chunk := stream.read(256 * 1024):
                self.offset = stream.tell()
                *records, self.pending = (self.pending + chunk).split(b'\n')
                for raw in records:
                    if not any(marker in raw for marker in (b'"task_started"', b'"task_complete"', b'"turn_aborted"')):
                        continue
                    try:
                        row = json.loads(raw)
                    except (ValueError, UnicodeError):
                        continue
                    if row.get('type') != 'event_msg':
                        continue
                    event = row['payload']
                    if event['type'] == 'task_started':
                        self.active = event['turn_id']
                    elif event['type'] in {'task_complete', 'turn_aborted'} and (self.active == event.get('turn_id') or self.active is None):
                        self.active = False
        if self.active is None and size > 1024 * 1024:
            raise RuntimeError('会话日志近期没有可核对的轮次边界，未发出继续指令')
        return self.active


class DesktopWake:
    def __init__(self, thread, workspace, run_dir):
        self.thread, self.workspace = thread, workspace
        self.run_dir = run_dir
        self.turns = None

    async def request(self, method, **params):
        return await self.rpc.request(method, {'threadId': self.thread, **params}, timeout=8)

    async def start(self):
        if not WINDOWS:
            raise RuntimeError('当前桌面唤起入口需要 Windows Codex')
        self.turns = None
        self.rpc = CodexRPC(self.run_dir / 'desktop-wake', require_login=False)
        queued_id = client_id = None
        try:
            await asyncio.wait_for(self.rpc.start(), 12)
            thread = (await self.request('thread/read', includeTurns=False))['thread']
            if thread['id'] != self.thread or Path(thread['cwd']).resolve() != self.workspace.resolve() or not thread.get('path'):
                raise RuntimeError('桌面会话的 ID、工作区或日志不匹配，未发出继续指令')
            self.turns = TurnLog(thread['path'])
            if active := await asyncio.to_thread(self.turns.read):
                return active
            if (await self.request('thread/queue/list', limit=1))['data']:
                raise RuntimeError('原桌面会话已有排队输入，请在桌面处理后继续')
            client_id = str(uuid.uuid4())
            result = await self.request('thread/queue/add', clientUserMessageId=client_id,
                                        input=[{'type': 'text', 'text': '继续'}])
            queued_id = result['queuedSubmission']['id']
            head = (await self.request('thread/queue/list', limit=1))['data']
            if head and head[0]['id'] != queued_id:
                raise RuntimeError('桌面队列已变化，未唤起其他排队输入')
            await asyncio.to_thread(os.startfile, f'codex://threads/wake/{self.thread}')
            async with asyncio.timeout(25):
                while not (active := await asyncio.to_thread(self.turns.read)):
                    await asyncio.sleep(.2)
            return active
        finally:
            try:
                if client_id and not queued_id:
                    rows = (await self.request('thread/queue/list'))['data']
                    queued_id = next((row['id'] for row in rows if row.get('clientUserMessageId') == client_id), None)
                if queued_id:
                    await self.request('thread/queue/delete', queuedSubmissionId=queued_id)
            finally:
                await self.rpc.close()

    async def active_turn(self):
        return await asyncio.to_thread(self.turns.read) if self.turns else None
