"""Read-only, run-owned tool facts. Never expose model reasoning or result bodies."""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from collections import deque
import math

from orchestrator.tool_facts import CODEX_NATIVE_ITEMS, native_shell_args, safe_text, request_summary, result_summary, timing_tool_id
from orchestrator.session_store import load_json
from orchestrator.control import control_database

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ITEMS = {'CommandExecution': 'commandExecution', 'FileChange': 'fileChange',
                 'McpToolCall': 'mcpToolCall', 'DynamicToolCall': 'dynamicToolCall', 'ImageView': 'imageView',
                 'ImageGeneration': 'ImageGeneration', 'WebSearch': 'WebSearch',
                 'CollabAgentToolCall': 'CollabAgentToolCall', 'CollabToolCall': 'CollabToolCall'}


def timestamp(value):
    try:
        when = datetime.fromisoformat(value)
        return when.timestamp() if when.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def mapping(value):
    return value if isinstance(value, dict) else {}


class BoundedTail:
    def __init__(self, path, budget=4*1024*1024, line_limit=4*1024*1024, *, expected_identity=None):
        self.path, self.budget, self.line_limit = path, budget, line_limit
        self.offset, self.pending, self.discard = 0, b'', False
        self.identity, self.skipped, self.loading = None, 0, False
        self.expected_identity, self.replaced = expected_identity, False

    def read(self):
        try:
            with self.path.open('rb') as stream:
                stat = os.fstat(stream.fileno())
                identity = (stat.st_dev, stat.st_ino)
                if self.expected_identity is not None and (identity != self.expected_identity or stat.st_size < self.offset):
                    self.replaced, self.loading = True, False
                    return []
                if self.replaced:
                    return []
                if identity != self.identity or stat.st_size < self.offset:
                    self.offset, self.pending, self.discard = 0, b'', False
                    self.identity = identity
                stream.seek(self.offset)
                raw = stream.read(self.budget)
                self.offset = stream.tell()
                self.loading = self.offset < stat.st_size
        except OSError:
            return []
        pieces = raw.split(b'\n')
        rows = []
        for index, part in enumerate(pieces):
            complete = index < len(pieces)-1
            if not self.discard:
                if len(self.pending)+len(part) > self.line_limit:
                    self.pending = b''
                    self.discard = True
                    self.skipped += 1
                else:
                    self.pending += part
            if complete:
                if not self.discard and self.pending:
                    try:
                        decoded = json.loads(self.pending)
                        if isinstance(decoded, dict): rows.append(decoded)
                        else: self.skipped += 1
                    except (ValueError, UnicodeError):
                        self.skipped += 1
                self.pending, self.discard = b'', False
        return rows


class ToolHistory:
    def __init__(self, directory, codex_home=None):
        self.directory = Path(directory).resolve()
        self.home = Path(codex_home or os.environ.get('CODEX_HOME') or Path.home()/'.codex').resolve()
        self.timing = BoundedTail(self.directory/'decision_timing.jsonl')
        self.claude = BoundedTail(self.directory/'agent_events.jsonl')
        self.app = BoundedTail(self.directory/'codex_events.jsonl')
        self.deliveries = BoundedTail(self.directory/'tool_deliveries.jsonl')
        self.desktop_marks = BoundedTail(self.directory/'desktop_turns.jsonl')
        self.desktop_public = BoundedTail(self.directory/'public_events.jsonl')
        self.receipts, self.delivery_states = {}, {}
        self.native = None
        self.app_facts = False
        self.rows, self.owned, self.attachments = {}, set(), {}
        self.owned_order = deque()
        self.image_messages, self.image_order = set(), deque()
        self.lock = threading.Lock()
        self.warning = ''
        self.session_id, self.locate_at = None, 0
        self.desktop_turn = None
        self.desktop_pending = {}
        self.desktop_bound = {}
        self.desktop_anchors = {}
        self.desktop_anchor_turns = {}
        self.desktop_legacy_turns = set()
        self.desktop_candidates = {}
        self.desktop_retained = {}
        self.desktop_windows = None
        self.desktop_starts = {}

    def _row(self, ident, name='', wall=0):
        if not isinstance(wall, (int, float)) or not math.isfinite(wall): wall = 0
        if ident not in self.rows:
            self._seq = getattr(self, '_seq', 0) + 1     # 读到的先后：没有时间的行按它排，不按随机的编号排
            self.rows[ident] = {'id': ident, 'tool': name, 'text': safe_text(name), 'wall': wall, 'seq': self._seq,
                                'status': 'running', 'parameters': None, 'result': None}
        row = self.rows[ident]
        if name and not row['tool']:
            row['tool'] = name
        if wall and not row['wall']:
            row['wall'] = wall
        return row

    def _complete(self, ident, name, args, contents, success):
        row = self._row(ident, name)
        row['text'], row['parameters'] = request_summary(name, args)
        row['result'] = result_summary(contents, success)
        row['status'] = 'failed' if success is False else 'returned' if success is True else 'unknown'

    def _app_event(self, event, session):
        params = mapping(event.get('params'))
        if params.get('threadId') not in (None, session):
            return
        method, item = event.get('method'), mapping(params.get('item'))
        fact = mapping(params.get('fact'))
        if method == 'tool/history' and fact.get('phase') in ('requested', 'returned'):
            ident = fact.get('id')
            if not isinstance(ident, str) or not ident:
                return
            self.app_facts = True
            row = self._row(ident, str(fact.get('tool') or ''), event.get('wall', 0))
            if fact.get('phase') == 'requested':
                row['text'] = safe_text(fact.get('text') or row['tool'], 220)
                parameters = fact.get('parameters')
                if isinstance(parameters, dict):
                    row['parameters'] = {safe_text(k, 80): safe_text(v, 1200) for k, v in list(parameters.items())[:32]}
            elif fact.get('phase') == 'returned':
                row['status'] = 'failed' if fact.get('success') is False else 'returned' if fact.get('success') is True else 'unknown'
                if isinstance(fact.get('result'), dict):
                    row['result'] = {safe_text(k, 80): (v if isinstance(v, (int, float, bool)) or v is None else safe_text(v, 120))
                                     for k, v in list(fact['result'].items())[:32]}
            return
        kind, ident = item.get('type'), item.get('id')
        if (method not in ('item/started', 'item/completed') or not isinstance(ident, str) or not ident
                or not isinstance(kind, str) or (kind != 'dynamicToolCall' and kind not in CODEX_NATIVE_ITEMS)):
            return
        # Old dynamic projections lack thread identity; only accept IDs owned by this run's timing.
        if kind == 'dynamicToolCall' and not params.get('threadId') and ident not in self.owned:
            return
        self.app_facts = True
        wall = params.get('startedAtMs') if method == 'item/started' else params.get('completedAtMs')
        wall = wall / 1000 if isinstance(wall, (int, float)) else event.get('wall', 0)
        name = item.get('tool') or ('Bash' if kind == 'commandExecution' else CODEX_NATIVE_ITEMS.get(kind, 'MCP'))
        row = self._row(ident, str(name), wall)
        if method == 'item/started' and wall:
            row['wall'] = wall
        if kind != 'dynamicToolCall':
            args = item.get('arguments')
            if kind == 'commandExecution':
                args = native_shell_args(item)
            elif kind == 'fileChange':
                changes = item.get('changes')
                args = {'path': ', '.join(str(c.get('path', '')) for c in (changes if isinstance(changes, list) else []) if isinstance(c, dict))[:1200]}
            elif kind == 'imageView':
                args = {'path': item.get('path', '')}
            row['text'], row['parameters'] = request_summary(str(name), args)
            if kind == 'commandExecution' and (command := row['parameters'].get('command')):
                row['text'] = safe_text(row['text'] + ' · ' + ' '.join(command.split()), 220)
        elif row['parameters'] is None:
            row['text'] = request_summary(str(name), {})[0]
        duration = item.get('durationMs')
        if isinstance(duration, (int, float)) and math.isfinite(duration) and duration >= 0:
            row.setdefault('duration_s', duration / 1000)
        if method == 'item/completed':
            status = item.get('status')
            success = item.get('success')
            if kind == 'commandExecution' and isinstance(item.get('exitCode'), int):
                success = item['exitCode'] == 0
                row['result'] = {'程序退出码': item['exitCode']}
            if status in ('failed', 'declined') or (kind == 'mcpToolCall' and item.get('error') is not None):
                success = False
            elif kind != 'dynamicToolCall' and status == 'completed' and success is None:
                success = True
            if kind != 'dynamicToolCall' or row['result'] is None:
                row['status'] = 'failed' if success is False else 'returned' if success is True else row['status'] if row['status'] in ('returned', 'failed') else 'unknown'
            if wall > row['wall']:
                row.setdefault('duration_s', wall - row['wall'])

    def _delivery_event(self, event, session):
        if event.get('thread') not in (None, session):
            return
        ident, receipt = event.get('call_id'), event.get('receipt')
        if isinstance(receipt, str) and receipt:
            if receipt not in self.receipts and len(self.receipts) >= 4096:
                self.receipts.pop(next(iter(self.receipts)))
            record = self.receipts.setdefault(receipt, {})
            # All phases carry audit metadata in current logs; tolerate out-of-order older phases.
            if isinstance(ident, str): record['id'] = ident
            if isinstance(event.get('images'), int): record['images'] = max(0, event['images'])
            if event.get('event') == 'recorded': record['status'] = 'recorded'
            elif record.get('status') != 'recorded':
                record['status'] = {'queued': 'queued', 'unconfirmed': 'unconfirmed', 'dropped': 'unconfirmed'}.get(event.get('event'), record.get('status', 'pending'))
            ident = record.get('id')
            if isinstance(ident, str):
                self.delivery_states[ident] = {k: record[k] for k in ('status', 'images') if k in record}
        elif isinstance(ident, str):
            if event.get('event') == 'observation_queued':
                self.delivery_states[ident] = {'images': event.get('images'), 'status': 'queued'}
            elif event.get('event') == 'observation_unconfirmed':
                self.delivery_states[ident] = {'status': 'unconfirmed'}

        while len(self.delivery_states) > 4096:
            self.delivery_states.pop(next(iter(self.delivery_states)))

    def _locate(self, state, external=False):
        ident = state.get('external_player' if external else 'session_id')
        if not isinstance(ident, str) or not re.fullmatch(r'[0-9a-f-]{36}', ident):
            return
        identity = (external, ident)
        if self.session_id != identity:
            self.native, self.session_id, self.locate_at = None, identity, 0
            self.desktop_turn = None
            self.desktop_pending.clear()
            self.desktop_anchor_turns.clear()
            self.desktop_legacy_turns.clear()
            self.desktop_candidates.clear()
            self.desktop_retained.clear()
            self.desktop_starts.clear()
        if self.native is not None or time.monotonic()-self.locate_at < 5:
            return
        self.locate_at = time.monotonic()
        sessions = self.home/'sessions'
        workspace = None
        if external:
            tag = state.get('agent')
            if not isinstance(tag, str) or tag != self.directory.parent.name or not re.fullmatch(r'[A-Za-z0-9_.-]+', tag):
                return
            workspace = ROOT/'workspaces'/(tag + ('-explore' if state.get('knowledge_profile') == 'explore' else ''))
        for candidate in sessions.glob('*/*/*/*'+ident+'*.jsonl'):
            path = candidate.resolve()
            if not path.is_relative_to(sessions.resolve()):
                continue
            try:
                with path.open('rb') as stream:
                    stat = os.fstat(stream.fileno())
                    line = mapping(json.loads(stream.readline(256000)))
                meta = mapping(line.get('payload'))
                cwd = Path(meta.get('cwd', '')).resolve()
                matches = cwd == workspace.resolve() if external else cwd.is_relative_to((ROOT/'runs').resolve())
                if line.get('type') == 'session_meta' and meta.get('id') == ident and matches:
                    fixed = (stat.st_dev, stat.st_ino) if external else None
                    self.native = BoundedTail(path, expected_identity=fixed)
                    self.warning = ''
                    return
            except (OSError, ValueError, TypeError):
                continue
        self.warning = '无法校验该会话的原生日志，暂仅显示本次主控记录的调用时间；参数未知。'

    def _desktop_event(self, event, start, end, legacy_windows):
        """Project native items without copying shell commands, patches or tool results."""
        payload = mapping(event.get('payload'))
        kind, turn = payload.get('type'), payload.get('turn_id')
        if event.get('type') == 'event_msg' and kind in ('task_started', 'task_complete', 'turn_aborted'):
            if kind == 'task_started':
                self.desktop_turn = turn if isinstance(turn, str) else None
                self.desktop_pending.clear()
            elif turn == self.desktop_turn:
                self.desktop_turn = None
                self.desktop_pending.clear()
            return
        if (event.get('type') == 'event_msg' and kind == 'error' and not payload.get('will_retry')
                and turn in (None, self.desktop_turn)):
            self.desktop_turn = None
            self.desktop_pending.clear()
            return
        wall = timestamp(event.get('timestamp'))
        if wall is None or self.desktop_turn is None:
            return
        if event.get('type') == 'response_item':
            if not start <= wall <= end:
                return
            meta = mapping(payload.get('internal_chat_message_metadata_passthrough'))
            if (meta.get('turn_id') or turn or self.desktop_turn) != self.desktop_turn:
                return
            ident = payload.get('call_id')
            if not isinstance(ident, str) or not ident:
                return
            if kind in ('function_call', 'custom_tool_call') and isinstance(name := payload.get('name'), str):
                if len(self.desktop_pending) >= 128:
                    self.desktop_pending.pop(next(iter(self.desktop_pending)))
                self.desktop_pending[ident] = (name, wall, False)
            elif kind in ('function_call_output', 'custom_tool_call_output') and ident in self.desktop_pending:
                name, started, has_native_item = self.desktop_pending.pop(ident)
                if not has_native_item and self._desktop_candidate_allowed(started, legacy_windows):
                    row = self._desktop_row('desktop:call:' + ident, safe_text(name, 80), started)
                    row.update(status='unknown', duration_s=max(0, wall-started), observed_wall=wall)
            return
        if event.get('type') != 'event_msg' or turn != self.desktop_turn or kind not in ('item_started', 'item_completed'):
            return
        item = mapping(payload.get('item'))
        item_kind, ident = item.get('type'), item.get('id')
        if not isinstance(item_kind, str) or not isinstance(ident, str) or not ident or item.get('source') == 'user_shell':
            return
        if kind == 'item_started' and ident not in self.desktop_starts:
            self.desktop_starts[ident] = wall
            if len(self.desktop_starts) > 480:
                self.desktop_starts.pop(next(iter(self.desktop_starts)))
        if not start <= wall <= end:
            return
        if item_kind in ('AgentMessage', 'ContextCompaction'):
            prefix = 'public:' if item_kind == 'AgentMessage' else 'system:compaction:'
            anchor = prefix + ident
            if anchor in self.desktop_anchors:
                self.desktop_legacy_turns.add(turn)
            self.desktop_anchor_turns[anchor] = turn
            if len(self.desktop_anchor_turns) > 256:
                self.desktop_anchor_turns.pop(next(iter(self.desktop_anchor_turns)))
            return
        name = DESKTOP_ITEMS.get(item_kind)
        if name is None and item_kind == 'Extension' and item.get('kind') == 'web.search':
            name = 'WebSearch'
        if name is None:
            return
        started_ms = payload.get('started_at_ms')
        duration = mapping(item.get('duration'))
        secs, nanos = duration.get('secs'), duration.get('nanos')
        elapsed = secs + nanos / 1e9 if type(secs) is int and type(nanos) is int and secs >= 0 and 0 <= nanos < 1e9 else 0
        began = (started_ms / 1000 if type(started_ms) in (int, float) and math.isfinite(started_ms)
                 else self.desktop_starts.get(ident, wall - elapsed))
        if began < start or not self._desktop_candidate_allowed(began, legacy_windows):
            return
        # Native items have their own stable IDs. Their containing Code Mode call
        # is a fallback for tools reported only via the response stream.
        for call_id, (tool, call_wall, covered) in self.desktop_pending.items():
            if not covered and call_wall <= wall and (tool == 'exec' or call_id == ident or tool == item.get('tool')):
                self.desktop_pending[call_id] = (tool, call_wall, True)
        public_name = {'commandExecution': 'Bash', 'fileChange': 'apply_patch', 'imageView': 'view_image'}.get(name, name)
        if name in ('mcpToolCall', 'dynamicToolCall'):
            public_name = str(item.get('tool') or 'MCP')
        row = self._desktop_row('desktop:item:' + ident, safe_text(public_name, 80), began)
        row['observed_wall'] = wall
        row['text'] = request_summary(public_name, None)[0]
        if kind == 'item_completed':
            code, status, success = item.get('exit_code'), item.get('status'), item.get('success')
            if type(code) is int:
                row['result'], success = {'程序退出码': code}, code == 0
            elif status in ('failed', 'declined') or item.get('error') is not None:
                success = False
            elif success is None and status == 'completed':
                success = True
            row['status'] = 'failed' if success is False else 'returned' if success is True else 'unknown'
            if wall > row['wall']:
                row['duration_s'] = wall - row['wall']

    def _desktop_candidate_allowed(self, wall, legacy_windows):
        windows = self.desktop_bound.get(self.desktop_turn, legacy_windows)
        return windows is None or any(low <= wall <= high for low, high in windows)

    def _desktop_row(self, ident, name, wall):
        row = self.desktop_candidates.get(ident)
        if row is None:
            if len(self.desktop_candidates) >= 480:
                speculative = next((key for key, value in self.desktop_candidates.items()
                                    if value['desktop_turn'] not in self.desktop_bound
                                    and value['desktop_turn'] not in self.desktop_legacy_turns), None)
                self.desktop_candidates.pop(speculative or next(iter(self.desktop_candidates)))
            row = {'id': ident, 'tool': name, 'text': name, 'wall': wall, 'status': 'running',
                   'parameters': None, 'result': None, 'desktop_turn': self.desktop_turn}
            self.desktop_candidates[ident] = row
        return row

    def _read_desktop(self, state):
        try:
            # The play clock can inherit started_wall from the previous run.
            start = datetime.strptime(self.directory.name, '%Y%m%d-%H%M%S').timestamp()
        except (ValueError, OSError, OverflowError):
            self.warning = '无法核对本次桌面试玩的起始时间。'
            return
        try:
            end = (self.directory/'summary.json').stat().st_mtime
        except OSError:
            end = math.inf
        source_end = end
        for mark in self.desktop_marks.read():
            turn, wall = mark.get('turn'), mark.get('wall')
            if (mark.get('thread') == state.get('external_player') and isinstance(turn, str)
                    and type(wall) in (int, float) and start <= wall <= end):
                intervals = self.desktop_bound.setdefault(turn, [])
                if mark.get('phase') == 'stop':
                    if intervals and intervals[-1][1] == math.inf:
                        intervals[-1] = (intervals[-1][0], wall)
                else:
                    if intervals and intervals[-1] == (wall, math.inf):
                        continue
                    if intervals and intervals[-1][1] == math.inf:
                        intervals[-1] = (intervals[-1][0], wall)
                    intervals.append((wall, math.inf))
        for row in self.desktop_public.read():
            ident = row.get('id')
            if isinstance(ident, str) and ident.startswith(('public:', 'system:compaction:')):
                self.desktop_anchors[ident] = None
                if len(self.desktop_anchors) > 256:
                    self.desktop_anchors.pop(next(iter(self.desktop_anchors)))
        self._locate(state, external=True)
        legacy_windows = []
        cursor = start
        control_path = control_database(self.directory)
        try:
            uri = control_path.as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True, timeout=.1)) as db:
                heartbeat = db.execute('SELECT data FROM state WHERE id=1').fetchone()
                if heartbeat:
                    controller = mapping(json.loads(heartbeat[0]))
                    last_wall = controller.get('wall')
                    if type(last_wall) in (int, float) and (controller.get('stopped') or time.time() - last_wall >= 5):
                        end = min(end, last_wall)
                actions = db.execute("SELECT kind,wall FROM actions WHERE status='submitted' AND kind IN "
                                     "('resume','pause','interrupt','stop','detach') ORDER BY id").fetchall()
                if any(kind == 'resume' for kind, _ in actions):
                    cursor = None
                for kind, wall in actions:
                    if kind == 'resume':
                        if cursor is None:
                            cursor = max(start, wall)
                    elif cursor is not None:
                        legacy_windows.append((cursor, wall))
                        cursor = None
        except (sqlite3.Error, ValueError):
            if control_path.exists():
                legacy_windows = self.desktop_windows
                cursor = None
        if legacy_windows is not None:
            if cursor is not None:
                legacy_windows.append((cursor, source_end))
            self.desktop_windows = legacy_windows
        self.desktop_legacy_turns.update(turn for ident, turn in self.desktop_anchor_turns.items() if ident in self.desktop_anchors)
        for index, event in enumerate(self.native.read() if self.native else [], 1):
            self._desktop_event(event, start, source_end, legacy_windows)
            if index % 128 == 0:
                self._retain_desktop_rows(legacy_windows, end)
        self._retain_desktop_rows(legacy_windows, end)
        if self.native and self.native.replaced:
            self.warning = '桌面原生日志已替换，暂不读取后续工具记录。'
        elif self.native:
            self.warning = '' if (state.get('external_player_wake') or self.desktop_bound or self.desktop_legacy_turns) else (
                '当前未启用桌面会话唤起，无法核对本次主控接管的原生工具轮次。')
        self.rows = {ident: row for ident, row in self.rows.items() if not ident.startswith('desktop:')}
        for ident, row in self.desktop_retained.items():
            self.rows[ident] = {k: v for k, v in row.items() if k not in ('desktop_turn', 'observed_wall')}

    def _retain_desktop_rows(self, legacy_windows, end):
        eligible = {}
        for row in {**self.desktop_retained, **self.desktop_candidates}.values():
            turn = row['desktop_turn']
            windows = self.desktop_bound.get(turn)
            if windows is not None:
                if legacy_windows is not None:
                    closed = [(low, high) for low, high in windows if high != math.inf]
                    opened = [(max(low, lower), upper) for low, high in windows if high == math.inf
                              for lower, upper in legacy_windows]
                    windows = closed + opened
            else:
                windows = (legacy_windows or ()) if turn in self.desktop_legacy_turns else ()
            for low, high in windows:
                high = min(high, end)
                if not low <= row['wall'] <= high:
                    continue
                if row['observed_wall'] > high or (high < math.inf and row['status'] == 'running'):
                    row = {**row, 'status': 'interrupted', 'result': None}
                    row.pop('duration_s', None)
                eligible[row['id']] = row
                break
        self.desktop_retained = dict(sorted(eligible.items(), key=lambda item: item[1]['wall'])[-240:])

    def snapshot(self, limit=50):
        with self.lock:
            for event in self.timing.read():
                ident = timing_tool_id(event.get('tool_id'))
                if event.get('event') == 'tool_requested' and isinstance(ident, str) and ident:
                    if ident not in self.owned:
                        if len(self.owned_order) >= 4096:
                            expired = self.owned_order.popleft()
                            self.owned.discard(expired)
                            self.rows.pop(expired, None)
                        self.owned.add(ident)
                        self.owned_order.append(ident)
                    self._row(ident, str(event.get('tool') or '').split(' · ')[0], event.get('wall', 0))
                elif event.get('event') == 'tool_completed' and isinstance(ident, str) and ident in self.owned:
                    row = self.rows.get(ident)
                    if row is None: continue  # Old, evicted calls cannot break current history.
                    if row['status'] == 'running': row['status'] = 'unknown'
                    row['duration_s'] = event.get('tool_active_s')
                elif event.get('event') == 'turn_ended':
                    pending = event.get('pending_tools')
                    for original in pending if isinstance(pending, list) else []:
                        ident = timing_tool_id(original)
                        if isinstance(ident, str) and ident in self.rows and self.rows[ident]['status'] == 'running':
                            self.rows[ident]['status'] = 'interrupted'
            try:
                state = mapping(load_json(self.directory/'run_state.json', encoding='utf-8-sig'))
            except (OSError, ValueError):
                state = {}
            if state.get('engine') == 'codex' and state.get('external_player'):
                self._read_desktop(state)
            elif state.get('engine') == 'codex':
                self._locate(state)
                if (self.directory/'codex_events.jsonl').exists() and not self.timing.loading:
                    for event in self.app.read():
                        self._app_event(event, state.get('session_id'))
                    for event in self.deliveries.read():
                        self._delivery_event(event, state.get('session_id'))
                if self.app_facts:
                    self.warning = ''
                for event in self.native.read() if self.native and not self.timing.loading else []:
                    payload = mapping(event.get('payload'))
                    item = mapping(payload.get('item'))
                    ident = item.get('id')
                    if (payload.get('type') == 'item_completed' and item.get('type') == 'DynamicToolCall'
                            and ident in self.owned and ident in self.rows):
                        row = self.rows[ident]
                        previous = dict(row)
                        self._complete(ident, item.get('tool', ''), item.get('arguments'), item.get('content_items'), item.get('success'))
                        # Legacy rollout only fills gaps; current run-owned facts remain authoritative.
                        if previous['parameters'] is not None:
                            row['parameters'], row['text'] = previous['parameters'], previous['text']
                        if previous['result'] is not None: row['result'] = previous['result']
                        if previous['status'] in ('returned', 'failed'): row['status'] = previous['status']
                    # New Codex image inputs are separate from the printable tool result.
                    event_key = (str(event.get('timestamp')), str(payload.get('id')))
                    if (payload.get('type') == 'message' and payload.get('role') == 'user'
                            and event_key not in self.image_messages):
                        target = None
                        matched_image = False
                        for block in payload.get('content') or []:
                            if not isinstance(block, dict): continue
                            text = block.get('text', '')
                            if isinstance(text, str) and text.startswith('（应用观测附件；属于本次工具结果，不是新任务）'):
                                try:
                                    target = json.loads(text.split('）', 1)[1]).get('call_id')
                                except ValueError:
                                    target = None
                            elif block.get('type') == 'input_image' and target in self.owned:
                                self.attachments[target] = self.attachments.get(target, 0)+1
                                matched_image = True
                                target = None
                        if matched_image:
                            if len(self.image_order) >= 4096:
                                self.image_messages.discard(self.image_order.popleft())
                            self.image_messages.add(event_key)
                            self.image_order.append(event_key)
            else:
                for event in self.claude.read():
                    message = mapping(event.get('message'))
                    content = message.get('content')
                    for block in content if isinstance(content, list) else []:
                        if not isinstance(block, dict): continue
                        if block.get('type') == 'tool_use':
                            ident = block.get('id')
                            if not isinstance(ident, str) or not ident: continue
                            row = self._row(ident, block.get('name', ''))
                            row['text'], row['parameters'] = request_summary(block.get('name', ''), block.get('input'))
                        elif block.get('type') == 'tool_result':
                            ident = block.get('tool_use_id')
                            if isinstance(ident, str) and ident in self.rows:
                                row = self.rows[ident]
                                row['result'] = result_summary(block.get('content'), not block.get('is_error', False))
                                row['status'] = 'failed' if block.get('is_error') else 'returned'
            retained = sorted(self.rows.values(), key=lambda row: (row['wall'], row.get('seq', 0), row['id']))[-240:]
            self.rows = {row['id']: row for row in retained}
            if (self.directory/'summary.json').exists():
                for row in retained:
                    if row['status'] == 'running': row['status'] = 'unknown'
            self.attachments = {key: value for key, value in self.attachments.items() if key in self.rows}
            selected = retained[-max(1, min(int(limit), 80)):]
            items = []
            for row in selected:
                item = dict(row)
                delivery = self.delivery_states.get(row['id'], {})
                item['attached_images'] = delivery.get('images', self.attachments.get(row['id']))
                if delivery.get('status'): item['attachment_status'] = delivery['status']
                items.append(item)
            tails = [self.timing, self.claude, self.app, self.deliveries, self.desktop_marks, self.desktop_public]
            if self.native:
                tails.append(self.native)
            skipped = sum(t.skipped for t in tails)
            scope = ('仅显示已核对接管轮次的桌面工具名称、状态和耗时。' if state.get('external_player') else
                     '仅本次运行最近记录；最多保留240条、展示50条。参数不证明模型已理解，Bash内部文件访问未细分。')
            return {'items': items, 'loading': any(t.loading for t in tails), 'warning': self.warning,
                    'skipped_lines': skipped, 'scope': scope}


_readers, _lock = {}, threading.Lock()


def read_tools(directory, limit=50):
    if directory is None:
        return {'items': [], 'warning': '尚无运行记录'}
    key = Path(directory).resolve()
    with _lock:
        if key not in _readers:
            if len(_readers) >= 6: _readers.pop(next(iter(_readers)))
            _readers[key] = ToolHistory(key)
        reader = _readers[key]
    return reader.snapshot(limit)
