"""Run-time map objectives, scope and progress. Game evidence comes from Bridge."""
import uuid
from copy import deepcopy
from dataclasses import dataclass

from .session_store import load_json, write_json


@dataclass(frozen=True, order=True)
class Map:
    sid: str
    mode: int

    @classmethod
    def read(cls, data):
        if (not isinstance(data, dict) or not isinstance(data.get('sid'), str) or not data['sid'].strip()
                or type(data.get('mode')) is not int or data['mode'] < 0):
            raise ValueError('地图须包含有效的 SID 和原生 mode')
        return cls(data['sid'], data['mode'])

    def json(self):
        return {'sid': self.sid, 'mode': self.mode}


def settled_chapter_menu(obs):
    menu = obs.get('menu') or {}
    return (obs.get('scene') == 'Overworld' and menu.get('ready') is True
            and menu.get('current') in {'OuiChapterSelect', 'OuiChapterPanel'})


def validate_task(value):
    if not isinstance(value, dict) or set(value) - {'start', 'campaign', 'goals', 'include_epilogue', 'allow'}:
        raise ValueError('地图任务须提供 goals，并可指定 start 和 campaign')
    start = Map.read(value['start']).json() if value.get('start') is not None else None
    campaign = value.get('campaign')
    if campaign is not None and (not start or not isinstance(campaign, dict)
                                 or set(campaign) != {'kind', 'id'}
                                 or campaign['kind'] not in ('level_set', 'level_set_tree', 'collab')
                                 or not isinstance(campaign['id'], str) or not campaign['id'].strip('/')):
        raise ValueError('跨图找路须指定起点和一个已加载的 LevelSet、LevelSet 分组或 collab')
    rows = value.get('goals')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError('须选 1～100 个顺序地图目标')
    include_epilogue = value.get('include_epilogue', True)
    if type(include_epilogue) is not bool:
        raise ValueError('include_epilogue 须为布尔值')
    allowed = value.get('allow', [])
    if not isinstance(allowed, list) or len(allowed) > 100:
        raise ValueError('allow 须为预授权地图列表')
    allowed = [entry.json() for entry in sorted({Map.read(item) for item in allowed})]
    goals = []
    for row in rows:
        if not isinstance(row, dict) or set(row) - {'map', 'kind', 'room', 'proof'}:
            raise ValueError('无效的地图目标')
        kind = row.get('kind')
        if kind not in ('enter', 'room', 'clear', 'lobby'):
            raise ValueError('地图目标须为入场、到达房间、通关或完成 lobby')
        goal = {'map': Map.read(row.get('map')).json(), 'kind': kind}
        if ('room' in row and kind != 'room') or ('proof' in row and kind != 'lobby'):
            raise ValueError('room 仅用于房间目标，proof 仅用于 lobby 目标')
        if kind == 'room':
            room = row.get('room')
            if not isinstance(room, str) or not room:
                raise ValueError('房间目标须提供实际房间名')
            goal['room'] = room
        if kind == 'lobby' and (proof := row.get('proof')) is not None:
            if not isinstance(proof, dict) or proof.get('kind') not in ('clear', 'heart'):
                raise ValueError('lobby 完成证据须为指定地图的通关或水晶心登记')
            goal['proof'] = {'map': Map.read(proof.get('map')).json(), 'kind': proof['kind']}
        goals.append(goal)
    if include_epilogue:
        summit = {'kind': 'clear', 'map': Map('Celeste/7-Summit', 0).json()}
        epilogue = {'kind': 'clear', 'map': Map('Celeste/8-Epilogue', 0).json()}
        expanded = []
        for index, goal in enumerate(goals):
            expanded.append(goal)
            if goal == summit and goals[index + 1:index + 2] != [epilogue]:
                expanded.append(epilogue)
        goals = expanded
    return {'start': start, 'campaign': campaign, 'goals': goals, 'include_epilogue': include_epilogue, 'allow': allowed}


def validate_extension(original, candidate, progress):
    total = len(original['goals'])
    if {**candidate, 'goals': candidate['goals'][:total]} != original:
        raise ValueError('地图任务只能在末尾追加，须保持原目标顺序、起点与放行配置')
    if len(candidate['goals']) == total:
        return
    index = progress.get('index')
    if type(index) is not int or not 0 <= index <= total:
        raise ValueError('原地图任务的进度记录无效')
    if index == total or progress.get('completed'):
        raise ValueError('原地图目标已全部登记完成，请另开任务')
    if len(candidate['goals']) > 100:
        raise ValueError('追加后的地图目标（含自动尾声）最多 100 项')


def read_checkpoint(directory, original, *, required=False):
    try:
        checkpoint = load_json(directory / 'map_task.json')
    except FileNotFoundError:
        if required:
            raise
        return {'spec': original}
    if not isinstance(checkpoint, dict) or 'index' not in checkpoint:
        raise ValueError('原地图任务的进度记录无效')
    return {'spec': original, **checkpoint}


def resume_spec(checkpoint, requested=None):
    original = validate_task(checkpoint['spec'])
    if requested is None:
        return original
    validate_extension(original, requested, checkpoint)
    return requested


class MapTask:
    def __init__(self, spec, catalog, directory, slot, *, save_state=True, checkpoint=None):
        self.spec = validate_task(spec)
        self.maps = {Map.read(row): row for row in catalog['maps']}
        self.slot = slot
        self.path = directory / 'map_task.json'
        checkpoint = read_checkpoint(directory, spec) if checkpoint is None else checkpoint
        self.state = dict(checkpoint) if 'index' in checkpoint else {
            'owner': uuid.uuid4().hex, 'epoch': None, 'sequence': 0, 'started': self.spec['start'] is None,
            'index': 0, 'events': [], 'grants': [], 'completed': False}
        self.state.pop('spec', None)
        self.start = Map.read(self.spec['start']) if self.spec['start'] is not None else None
        if self.start is not None:
            self._require(self.start)
        self.preauthorized = set()
        for row in self.spec['allow']:
            key = Map.read(row)
            self._require(key)
            self.preauthorized |= self._map_scope(key, broad=False)
        self.campaign_maps = None
        if campaign := self.spec['campaign']:
            kind, name = campaign['kind'], campaign['id']
            if kind == 'level_set_tree':
                self.campaign_maps = {key for key, row in self.maps.items() if
                                      (group := row.get('level_set') or '') == name or group.startswith(name + '/')}
            else:
                self.campaign_maps = {key for key, row in self.maps.items() if row.get(kind) == name}
            if not self.campaign_maps:
                raise ValueError('指定 campaign 没有加载任何地图')
            self.campaign_maps.add(self.start)
        self._validate_goals(self.goals)
        # A resumed task may refer to a Mod that has since been disabled.
        for grant in self.state['grants']:
            self._require(Map.read(grant))
        if previous := self.state.get('settling'):
            self._require(Map.read(previous))
        for request in self.pending_requests() + self.unsynced_decisions():
            self._require(Map.read(request['map']))
        if Map('Celeste/7-Summit', 0) in self.maps:
            summit = Map('Celeste/7-Summit', 0)
            epilogue = Map('Celeste/8-Epilogue', 0)
            self.native_routes = {summit: epilogue} if epilogue in self.maps else {}
        else:
            self.native_routes = {}
        if save_state:
            self.persist()

    @property
    def goals(self):
        return self.spec['goals']

    def _validate_goals(self, goals):
        for goal in goals:
            key = Map.read(goal['map'])
            row = self._require(key)
            if self.campaign_maps is not None and key not in self.campaign_maps:
                raise ValueError(f'目标不在指定 campaign 中：{key.sid}')
            if goal['kind'] == 'lobby' and row.get('lobby_role') != 'lobby':
                raise ValueError(f'运行时未确认目标是 lobby：{key.sid}')
            if proof := goal.get('proof'):
                proof_map = Map.read(proof['map'])
                info = self._require(proof_map)
                if proof_map != key and (proof['kind'] != 'clear' or info.get('lobby_role') != 'heart_side'
                                         or info.get('lobby_sid') != key.sid):
                    raise ValueError('指定证据与 lobby 不匹配')

    def append_goal(self, goal, expected_total):
        if expected_total != len(self.goals):
            raise ValueError('地图目标列表已变化，请刷新后重试')
        candidate = validate_task({**self.spec, 'goals': [*self.goals, goal]})
        validate_extension(self.spec, candidate, self.state)
        self._validate_goals(candidate['goals'][expected_total:])
        self.persist(spec=candidate)

    def _require(self, key):
        if key not in self.maps:
            raise ValueError(f'游戏未加载地图 {key.sid}（mode {key.mode}）')
        return self.maps[key]

    def _map_name(self, key):
        row = self.maps[key]
        return row.get('name_zh') or row.get('name') or key.sid

    def _map_side(self, key):
        row = self.maps[key]
        return row.get('side_label') or row.get('side')

    def _describe_goal(self, goal):
        key = Map.read(goal['map'])
        return dict(goal, name=self._map_name(key), side=self._map_side(key))

    def persist(self, state=None, *, spec=None):
        state = self.state if state is None else state
        spec = self.spec if spec is None else spec
        # Entering a campaign can expand scope without advancing the goal.
        # Retire covered requests in the same snapshot as any scope change.
        requests = state.get('requests', [])
        if any(r['state'] == 'pending' and self._current_request(r, state) for r in requests):
            allowed = self.allowed(state)
            state = {**state, 'requests': [
                {**r, 'state': 'covered'} if r['state'] == 'pending' and self._current_request(r, state)
                and Map.read(r['map']) in allowed else r for r in requests]}
        write_json(self.path, {**state, 'spec': spec}, indent=2)
        self.spec = spec
        self.state = state

    def current(self, state):
        return self.goals[min(state['index'], len(self.goals) - 1)]

    def allowed(self, state=None):
        state = self.state if state is None else state
        grants = {m for grant in state['grants'] for m in self._map_scope(Map.read(grant), broad=False)}
        allowed = self.preauthorized | grants
        if not state['started']:
            return self._map_scope(self.start, broad=False) | allowed
        if self.campaign_maps is not None:
            return self.campaign_maps | allowed
        goal = self.current(state)
        key = Map.read(goal['map'])
        allowed |= self._map_scope(key, broad=goal['kind'] == 'lobby' or self.maps[key].get('lobby_role') == 'heart_side')
        if previous := state.get('settling'):
            key = Map.read(previous)
            allowed |= self._map_scope(key, broad=False) - {key}
        return allowed

    def _map_scope(self, key, *, broad):
        lobby = self.maps[key].get('lobby_sid')
        return {key, *(m for m, row in self.maps.items() if lobby and
                       (m.sid == lobby and m.mode == 0 or broad and row.get('lobby_sid') == lobby and m.sid != lobby))}

    def request(self, value, reason, *, recovery=False):
        key = Map.read(value)
        self._require(key)
        if self.state['index'] >= len(self.goals) and not recovery:
            raise ValueError('最后一个地图目标已登记，目前只需完成结算，不能再申请其他地图')
        if key in self.allowed():
            return {'state': 'allowed', 'map': key.json()}
        for request in self.unsynced_decisions():
            if request['map'] == key.json():
                return request
            if request['state'] == 'approved' and key in self._map_scope(Map.read(request['map']), broad=False):
                return {'state': 'pending', 'map': key.json(), 'sync_pending': True}
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 400:
            raise ValueError('申请理由须为 1～400 字')
        state = deepcopy(self.state)
        requests = state.setdefault('requests', [])
        for request in requests:
            if self._current_request(request, state) and request['map'] == key.json():
                return request
        if len(requests) >= 100:
            raise ValueError('本次运行的地图申请已满')
        request = {'id': uuid.uuid4().hex, 'index': state['index'], 'map': key.json(),
                   'name': self.maps[key].get('name_zh') or self.maps[key].get('name') or key.sid,
                   'reason': reason.strip(), 'state': 'pending'}
        if recovery:
            request['recovery'] = True
        requests.append(request)
        self.persist(state)
        return request

    def _current_request(self, request, state):
        return (request['index'] == state['index'] and request['state'] not in ('expired', 'covered')
                and (state['index'] < len(self.goals) or request.get('recovery')))

    def expire_recoveries(self, current=None):
        stale = [r for r in self.pending_requests() if r.get('recovery') and Map.read(r['map']) != current]
        if stale:
            state = deepcopy(self.state)
            for row in state['requests']:
                if row in stale:
                    row['state'] = 'expired'
            self.persist(state)

    def decision_history(self):
        return [r for r in self.state.get('requests', []) if r['state'] in ('approved', 'denied')
                and not r.get('sync_pending') and self._current_request(r, self.state)]

    def unsynced_decisions(self):
        return [r for r in self.state.get('requests', []) if r.get('sync_pending') and self._current_request(r, self.state)]

    @staticmethod
    def _grant(state, request):
        if request['map'] not in state['grants']:
            state['grants'].append(request['map'])

    def confirm_decisions(self):
        if not self.unsynced_decisions():
            return []
        state = deepcopy(self.state)
        confirmed = []
        for row in state['requests']:
            if self._current_request(row, state) and row.pop('sync_pending', False):
                if row['state'] == 'approved':
                    self._grant(state, row)
                confirmed.append(row)
        self.persist(state)
        return confirmed

    def resolve(self, request_id, approve, *, require_sync=False):
        state = deepcopy(self.state)
        request = next((r for r in state.get('requests', []) if r['id'] == request_id), None)
        if not request or not self._current_request(request, state):
            raise ValueError('地图申请已过期')
        decision = 'approved' if approve else 'denied'
        if request['state'] == decision:
            return request
        if request['state'] != 'pending':
            raise ValueError('地图申请已有不同决定')
        if Map.read(request['map']) in self._proposed_scope():
            raise ValueError('其他申请已覆盖这张地图，请先核对同步状态')
        request['state'] = decision
        if require_sync:
            request['sync_pending'] = True
        elif approve:
            self._grant(state, request)
        self.persist(state)
        return request

    def _proposed_scope(self):
        allowed = self.allowed()
        for row in self.unsynced_decisions():
            if row['state'] == 'approved':
                allowed |= self._map_scope(Map.read(row['map']), broad=False)
        return allowed

    def admission(self, *, sync=False):
        allowed = self._proposed_scope() if sync else self.allowed()
        return {'owner': self.state['owner'], 'slot': self.slot,
                'maps': [key.json() for key in sorted(allowed)],
                'epoch': self.state['epoch'], 'watermark': self.state['sequence'],
                'transit': [self.state['settling']] if self.state.get('settling') else [],
                'routes': [{'source': a.json(), 'target': b.json()} for a, b in self.native_routes.items()
                           if a in allowed or self.state.get('settling') == a.json()]}

    def observe(self, obs):
        """Commit real observations before the bridge may discard their events."""
        if obs.get('map_task_owner') != self.state['owner']:
            raise RuntimeError('桥接未确认当前地图任务的范围')
        if (obs.get('save') or {}).get('slot') != self.slot:
            return False
        current_level = obs.get('level') if obs.get('scene') == 'Level' else None
        live = Map.read(current_level) if current_level and 'mode' in current_level else None
        epoch = obs.get('map_task_epoch')
        if not isinstance(epoch, str) or not epoch:
            raise RuntimeError('桥接未报告地图任务事件代次')
        state = dict(self.state)
        updated = state['epoch'] != epoch
        if updated:
            state.update(epoch=epoch, sequence=0)
        for event in obs.get('map_task_facts', []):
            seq = event['sequence']
            if seq <= state['sequence']:
                continue
            map_key = Map.read(event['map'])
            state['sequence'] = seq
            updated = True
            previous = state.get('settling')
            native_exit = previous and self.native_routes.get(Map.read(previous)) == map_key
            if map_key not in self.allowed(state) and previous != map_key.json() and not native_exit:
                continue
            if not state['started'] and event['kind'] == 'enter' and map_key == self.start:
                state['started'] = True
                if map_key not in self.allowed(state):
                    state['settling'] = map_key.json()
            if event['kind'] in ('clear', 'heart'):
                state['events'] = [*state['events'], {**event, 'epoch': epoch}]
            if state['started'] and state['index'] < len(self.goals) and self._matches(event, state):
                prior_goal = self.current(state)
                state['index'] += 1
                # The same completion can satisfy one adjacent parent-lobby goal.
                if (prior_goal['kind'] == 'clear' and state['index'] < len(self.goals)
                        and self.current(state)['kind'] == 'lobby' and self._matches(event, state)):
                    state['index'] += 1
                state['grants'] = []
                state['settling'] = (map_key.json() if event['kind'] == 'clear'
                                           or state['index'] < len(self.goals) else None)
                state['last_match'] = event
                if event['kind'] == 'heart' and state['index'] == len(self.goals):
                    state['heart_pending_at'] = obs.get('frame')
        if not state['started'] and live == self.start:
            state['started'] = True
            if live not in self.allowed(state):
                state['settling'] = live.json()
            updated = True
        previous = state.get('settling')
        settled_menu = settled_chapter_menu(obs)
        if previous and not obs.get('saving') and (settled_menu
                or live is not None and live != Map.read(previous) and obs.get('controllable')):
            returning_lobby = live in self._map_scope(Map.read(previous), broad=False)
            continuing_native_exit = (state['index'] < len(self.goals) and live is not None
                                      and (returning_lobby or obs.get('summitEpilogue'))
                                      and live not in self.allowed({**state, 'settling': None}))
            state['settling'] = live.json() if continuing_native_exit else None
            updated = True
        if 'heart_pending_at' in state:
            level_ready = live is not None and obs.get('controllable') and not (current_level or {}).get('inCutscene')
            if ((level_ready or settled_menu) and not obs.get('saving') and not obs.get('storyInput')
                    and obs.get('frame') != state['heart_pending_at']):
                del state['heart_pending_at']
                updated = True
        if (state['index'] == len(self.goals) and not state.get('settling')
                and 'heart_pending_at' not in state and not state['completed']):
            state['completed'] = True
            updated = True
        if updated:
            self.persist(state)
        return updated

    def _matches(self, event, state):
        goal = self.current(state)
        if goal['kind'] == 'lobby':
            proof = goal.get('proof')
            if proof:
                return event['map'] == proof['map'] and event['kind'] == proof['kind']
            return event['kind'] == 'clear' and (event['map'] == goal['map']
                or (self.maps[Map.read(event['map'])].get('clears_lobby_sid') == goal['map']['sid']
                    and goal['map']['mode'] == 0))
        if event['map'] != goal['map']:
            return False
        if goal['kind'] == 'room':
            return event['kind'] in ('enter', 'room') and event['room'] == goal['room']
        return event['kind'] == goal['kind']

    def pending_requests(self):
        """当前目标下用户还没决定的范围外地图申请。"""
        state = self.state
        return [r for r in state.get('requests', []) if self._current_request(r, state) and r['state'] == 'pending']

    def status(self):
        state = self.state
        goals = self.goals
        goal = self.current(state)
        key = Map.read(goal['map'])
        known_proof = (goal['kind'] != 'lobby' or 'proof' in goal
                       or any(row.get('clears_lobby_sid') == key.sid for row in self.maps.values()))
        return {'goal': goal, 'name': self._map_name(key), 'side': self._map_side(key),
                'allowed': [key.json() for key in sorted(self.allowed(state))],
                'requests': self.pending_requests(), 'sync_pending': self.unsynced_decisions(),
                'remaining': [self._describe_goal(future) for future in goals[state['index'] + 1:]],
                'index': state['index'], 'total': len(goals), 'started': state['started'],
                'completed': state['completed'], 'unverifiable': goal['kind'] == 'lobby' and not known_proof and not state['completed']}
