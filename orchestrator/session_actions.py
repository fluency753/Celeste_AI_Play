"""HUD session lifecycle. Preparation runs independently; game entry always needs a separate click."""
import json
from pathlib import Path
import re
import threading
import time
import uuid

from . import profiles
from .background import launch
from .chat import can_wake
from .config import REPO_ROOT, RunConfig
from .control import RunControl
from .runtimes import runtime, config_from_state
from .session_store import write_json
from .conversations import login_refresh_allowance, read_json, release_chat, start_chat, prepare_target

_lock = threading.RLock()
_monitors = set()
BUSY = {"preparing", "connecting", "starting", "naming"}


def require_idle(current):
    control = RunControl(current).snapshot()
    if not control.get('connected') and read_json(current/'run_state.json').get('session_kind') in {'idle','standby'}:
        return
    if not can_wake(current) or (control.get('connected') and not control.get('chat_only')):
        raise ValueError('请先停止试玩并保存录像，再管理会话')
    if control.get('connected') and control.get('phase') == 'chatting':
        raise ValueError('agent 正在回复，请等回复结束')


def operation_status(anchor):
    if anchor is None:
        return {}
    operation = read_json(anchor / 'session_operation.json')
    if not operation:
        pending = read_json(REPO_ROOT / 'local/hud-session-operation.json')
        if pending.get('status') in BUSY and pending.get('agent') == anchor.parent.name:
            operation = pending
    if operation.get('status') in BUSY:
        _monitor(anchor, operation)
    return {k: operation[k] for k in ('id', 'kind', 'status', 'error', 'save_name') if k in operation}


def store_operation(anchor, operation, *, new=False):
    with _lock:
        write_json(anchor / 'session_operation.json', operation)
        pointer = REPO_ROOT / 'local/hud-session-operation.json'
        previous = read_json(pointer)
        if new or previous.get('id') in {None, operation['id']}:
            write_json(pointer, operation)


def _monitor(anchor, operation):
    with _lock:
        if operation['id'] in _monitors:
            return
        _monitors.add(operation['id'])
    threading.Thread(target=_finish, args=(anchor, operation), daemon=True, name='hud-session').start()


def _finish(anchor, operation):
    previous = Path(operation['previous'])
    try:
        startup_allowance = login_refresh_allowance(previous) if operation['kind'] == 'play' else 0
        if operation['status'] == 'naming':
            name_host = Path(operation['host'])
            deadline = time.monotonic() + 240 + startup_allowance
            while time.monotonic() < deadline:
                status = read_json(name_host / 'status.json')
                if status.get('state') in {'exited', 'failed'}:
                    if status.get('state') == 'failed' or status.get('exit_code') != 0:
                        raise RuntimeError('存档取名失败：' + (name_host / 'output.log').read_text(encoding='utf-8',errors='replace')[-800:])
                    break
                time.sleep(.25)
            else:
                raise RuntimeError('存档取名超时，没有开始试玩')
            from .saves import validate_selection
            from .save_naming import parse_name
            result = read_json(previous / 'save_name_result.json')
            if result.get('request_id') != operation['id']:
                raise ValueError('没有收到本次会话的取名结果，没有开始试玩')
            options = operation['play_options']
            options['save'] = validate_selection(parse_name(result.get('name')), True, options['chapter'])
            host, _ = _launch_play(previous, options)
            operation.update(host=str(host), status='starting', save_name=options['save'])
            store_operation(anchor, operation)
        host = Path(operation['host'])
        deadline = time.monotonic() + (65 * 60 if operation['kind'] == 'new' else 180 + startup_allowance)
        while time.monotonic() < deadline:
            status = read_json(host / 'status.json')
            if operation['kind'] == 'play':
                latest = (REPO_ROOT / 'runs/latest.txt')
                path = latest.read_text(encoding='utf-8').strip() if latest.exists() else ''
                if path and path != operation['latest_before']:
                    control = RunControl(Path(path)).snapshot()
                    if control.get('connected') and not control.get('chat_only'):
                        operation['status'] = 'ready'
                        return
            if status.get('state') in {'exited', 'failed'}:
                if status.get('exit_code', 1) != 0 or status.get('state') == 'failed' or operation['kind'] == 'play':
                    if operation['kind'] == 'new' and operation.get('engine') == 'codex':
                        from .codex_container import CodexLoginRequired
                        from .container import container_name
                        expected = container_name(operation['agent'] + '-explore')
                        prepared = read_json(Path(operation['directory']) / 'prepare_summary.json')
                        if prepared.get('login_required') == expected:
                            raise CodexLoginRequired(expected)
                    raise RuntimeError('后台启动失败：' + (host / 'output.log').read_text(encoding='utf-8', errors='replace')[-1200:])
                break
            time.sleep(.25)
        else:
            raise RuntimeError('后台操作超时，请检查运行日志')
        directory = Path(operation['directory'])
        prepared = read_json(directory / 'prepare_summary.json')
        if not prepared.get('kb_study', {}).get('complete') or prepared.get('quick_check') or not prepared.get('session_id'):
            raise ValueError('准备未完成，未切换原会话')
        metrics = prepared['metrics']
        engine = operation.get('engine', 'codex')
        provider = operation.get('provider', 'codex')
        if prepared.get('engine', 'codex') != engine or prepared.get('provider', 'codex') != provider:
            raise ValueError('准备结果的执行器身份与本次请求不一致')
        if prepared.get('profile') != operation.get('profile'):
            raise ValueError('准备结果的配置与本次请求不一致')
        if prepared.get('environment') != operation.get('environment'):
            raise ValueError('准备结果的运行环境与本次请求不一致')
        state = {'engine': engine, 'provider': provider, 'agent': operation['agent'], 'save': '',
                 'model': metrics['model'], 'requested_model':prepared.get('requested_model', metrics['model']), 'effort': metrics['effort'], 'session_id': prepared['session_id'],
                 'knowledge_profile': 'explore', 'session_kind': 'ready', 'session_name': operation['name'],
                 'codex_player_login': prepared.get('codex_player_login') is True,
                 'prepared_dir': str(directory), 'runtime': prepared.get('runtime', 'container'),
                 'sim': False, 'sim_assist': False,
                 'max_minutes': 1000,
                 **{key: prepared[key] for key in ('profile', 'environment', 'session_storage', 'session_container',
                                                  'kb_deny', 'kb_allow', 'kb_required') if key in prepared}}
        write_json(directory / 'run_state.json', state)
        if runtime(engine).fast:
            RunControl(directory).set_fast(operation['fast'])
        RunControl(directory).set_cutscene_mode(operation.get('cutscene_mode','auto'))
        operation['status'] = 'connecting'
        store_operation(anchor, operation)
        target = prepare_target(anchor, {'id': prepared['session_id'], 'directory': str(directory)})
        # Keep token data from preparation, but never copy old conversation text into this new session.
        start_chat(target)
        write_json(anchor / 'hud_session.json', {'relative': str(target.relative_to(anchor))})
        operation['status'] = 'ready'
    except Exception as exc:
        from .codex_container import CodexLoginRequired
        operation.update(status='login_required' if isinstance(exc, CodexLoginRequired) else 'error', error=str(exc))
        if operation['kind'] == 'play':
            latest = REPO_ROOT / 'runs/latest.txt'
            path = latest.read_text(encoding='utf-8').strip() if latest.exists() else ''
            if path and path != operation['latest_before'] and read_json(Path(path) / 'run_state.json').get('agent') == operation['agent']:
                latest.write_text(operation['latest_before'], encoding='utf-8')
        previous_state = read_json(previous/'run_state.json')
        shared_login_needed = isinstance(exc, CodexLoginRequired) and previous_state.get('codex_player_login') is True
        if previous_state.get('session_id') and not shared_login_needed:
            try:
                start_chat(previous)
            except Exception as restore:
                operation['error'] += f'；原会话可稍后手动唤起：{restore}'
    finally:
        store_operation(anchor, operation)
        with _lock:
            _monitors.discard(operation['id'])


def create_session(anchor, current, options):
    require_idle(current)
    if operation_status(anchor).get('status') in BUSY:
        raise ValueError('已有会话操作正在进行')
    if options == {'retry_login': True}:
        previous = read_json(anchor / 'session_operation.json')
        if (previous.get('status') != 'login_required' or previous.get('kind') != 'new'
                or previous.get('engine') != 'codex' or previous.get('previous') != str(current)):
            raise ValueError('当前没有等待授权的新会话，请刷新 HUD')
        ident = uuid.uuid4().hex[:10]
        directory = REPO_ROOT / 'runs' / previous['agent'] / (time.strftime('%Y%m%d-%H%M%S') + '-' + ident)
        operation = {**previous, 'id': ident, 'directory': str(directory), 'status': 'preparing'}
        operation.pop('error', None)
        return _launch_preparation(anchor, current, operation)
    if not isinstance(options, dict) or set(options) - {'name', 'model', 'effort', 'engine', 'provider', 'profile'}:
        raise ValueError('新会话参数无效')
    profile = profiles.check(options['profile']) if 'profile' in options else profiles.selected()
    name, model, effort = options.get('name', ''), options.get('model', ''), options.get('effort', 'high')
    if not all(isinstance(value, str) for value in (name, model, effort)):
        raise ValueError('名称、模型和推理强度须为文字')
    name, model = name.strip(), model.strip()
    from .efforts import valid_effort
    if len(name) > 60 or not re.fullmatch(r'[A-Za-z0-9._:/-]{0,100}', model) or not valid_effort(effort):
        raise ValueError('名称最多60字，模型须为模型标识，推理强度须为有效档位')
    engine = options.get('engine', 'codex')
    provider = options.get('provider', 'codex' if engine == 'codex' else 'anthropic')
    if not isinstance(engine,str) or not isinstance(provider,str):
        raise ValueError('执行器和提供方参数无效')
    adapter = runtime(engine)
    cfg = adapter.configure(RunConfig(agent='pending',save='',model=model), provider)
    from .execution import environment_form_value
    from .machine_settings import load as machine_settings
    cfg.environment = environment_form_value(machine_settings()['runtime'])
    model, effort = adapter.resolve(model, effort, cfg.provider)
    adapter.token(cfg)
    ident = uuid.uuid4().hex[:10]
    agent = engine + '-hud-' + ident
    stamp = time.strftime('%Y%m%d-%H%M%S')
    directory = REPO_ROOT / 'runs' / agent / stamp
    fast = RunControl(current).fast_preference()
    operation = {'id': ident, 'kind': 'new', 'status': 'preparing', 'previous': str(current),
                 'directory': str(directory), 'agent': agent, 'name': name or '新会话 ' + time.strftime('%H:%M'),
                 'fast': bool(fast) if adapter.fast else False, 'engine':engine, 'provider':cfg.provider,
                 'model':model, 'effort':effort, 'profile':profile, 'environment':cfg.environment}
    operation['cutscene_mode']=RunControl(current).cutscene_preference() or read_json(current/'run_state.json').get('cutscene_mode','auto')
    return _launch_preparation(anchor, current, operation)


def _launch_preparation(anchor, current, operation):
    release_chat(current)
    try:
        host, _ = launch(['--engine',operation['engine'],'--provider',operation['provider'],'--agent',operation['agent'],
                          '--knowledge','explore','--model',operation['model'],'--effort',operation['effort'],
                          '--output',operation['directory'],'--hud-managed','--fast','on' if operation['fast'] else 'off']
                         + (['--profile', operation['profile']] if operation.get('profile') else [])
                         + (['--environment', operation['environment']] if operation.get('environment') else [])
                         + (['--codex-player-login'] if operation['engine'] == 'codex' else []),
                         service='prepare')
    except Exception:
        if can_wake(current):
            start_chat(current)
        raise
    operation['host'] = str(host)
    store_operation(anchor, operation, new=True)
    _monitor(anchor, operation)
    return operation_status(anchor)


def disconnect(anchor, current):
    require_idle(current)
    if operation_status(anchor).get('status') in BUSY:
        raise ValueError('请等待会话操作完成')
    release_chat(current)


def play_session(anchor, current, options):
    require_idle(current)
    if operation_status(anchor).get('status') in BUSY:
        raise ValueError('已有会话操作正在进行')
    state = read_json(current / 'run_state.json')
    if state.get('session_kind') != 'ready':
        raise ValueError('请先新建并准备会话；旧试玩请使用续跑入口')
    if (not isinstance(options, dict) or not {'chapter','save','create_save','save_slot'} <= set(options)
            or set(options)-{'chapter','save','create_save','save_slot','scope','completion_policy','sim_assist',
                             'recording_mode','freeze_chapter_select','freeze_file_select','freeze_main_menu'}):
        raise ValueError('请显式选择存档及是否新建')
    from .launch_options import recording_options
    options = {**options, **recording_options(options)}
    from .play_scope import chapter_sequence,sim_available,completion_policy
    chapter_sequence(options['chapter'],options.get('scope','chapter'))
    options['completion_policy'] = completion_policy(options.get('scope','chapter'),options.get('completion_policy'))
    if options.get('scope') == 'visited' and options['create_save']:
        raise ValueError('已到访地图自由探索需要已有存档；新存档请先正常游玩')
    if type(options.get('sim_assist',False)) is not bool:
        raise ValueError('模拟辅助须为开或关')
    if options.get('sim_assist') and not sim_available(REPO_ROOT):
        raise ValueError('未安装模拟器，可关闭有限模拟辅助后开始')
    from .saves import validate_selection
    if not options['create_save'] and type(options['save_slot']) is not int:
        raise ValueError('请选择已有存档的槽位')
    auto_name = options['create_save'] is True and isinstance(options['save'],str) and not options['save'].strip()
    if auto_name:
        if options['chapter'] != 0 or options['save_slot'] is not None:
            raise ValueError('新存档须从序章（0）开始并使用空槽位')
        if RunControl(current).pending():
            raise ValueError('请等待当前消息处理完成后再开始')
        save = ''
    else:
        save = validate_selection(options['save'], options['create_save'], options['chapter'], options['save_slot'])
    directory = Path(state['prepared_dir']).resolve()
    if (REPO_ROOT / 'runs').resolve() not in directory.parents:
        raise ValueError('准备目录不属于本项目')
    cfg = config_from_state(state)
    cfg.save = save
    runtime(cfg.engine).token(cfg)
    from .prepared import load_preparation
    from .kb_study import KbStudy
    from .kb_access import prepare_view
    prepare_view(cfg)
    load_preparation(str(directory), cfg, KbStudy(cfg.kb_dir, 60, required=cfg.kb_required))
    # Chat may have been forked when a desktop client owned the preparation thread.
    preparation = read_json(directory / 'prepare_summary.json')
    latest = REPO_ROOT / 'runs/latest.txt'
    before = latest.read_text(encoding='utf-8').strip() if latest.exists() else ''
    release_chat(current)
    operation = {'id': uuid.uuid4().hex, 'kind':'play', 'status':'naming' if auto_name else 'starting',
                 'previous':str(current), 'latest_before':before, 'agent': state['agent']}
    try:
        if auto_name:
            host, _ = launch(['--run',str(current),'--name-save',operation['id']],service='chat')
            operation['play_options'] = dict(options)
        else:
            host, _ = _launch_play(current, options)
    except Exception:
        if can_wake(current):
            start_chat(current)
        raise
    operation['host'] = str(host)
    store_operation(anchor, operation, new=True)
    _monitor(anchor, operation)
    return operation_status(anchor)


def _launch_play(current, options):
    from .launch_options import recording_args
    from .play_scope import chapter_sequence,completion_policy
    scope = options.get('scope','chapter')
    chapter_sequence(options['chapter'],scope)
    completion = completion_policy(scope,options.get('completion_policy'))
    if scope == 'visited' and (options.get('create_save') or type(options.get('save_slot')) is not int):
        raise ValueError('已到访地图自由探索须选择已有存档槽位')
    capture_args = recording_args(options)  # validate before any preparation writes or launches
    from .machine_settings import load as machine_settings
    from .pause_callback import COMMAND_KEYS
    machine = machine_settings()
    callback_args = [argument for key in COMMAND_KEYS if machine[key]
                     for argument in ('--' + key.replace('_', '-'), machine[key])]
    state = read_json(current / 'run_state.json')
    directory = Path(state['prepared_dir']).resolve()
    preparation = read_json(directory / 'prepare_summary.json')
    preparation['session_id'] = state['session_id']
    write_json(directory / 'prepare_summary.json', preparation)
    fast = RunControl(current).fast_preference()
    if fast is not None:
        RunControl(directory).set_fast(fast)
    manual_effort=RunControl(current).effort_preference()
    RunControl(directory).set_effort(manual_effort)
    mode=RunControl(current).cutscene_preference() or state.get('cutscene_mode','auto')
    if scope == 'visited' or completion == 'continue':
        mode = 'agent'
    RunControl(directory).set_cutscene_mode(mode)
    return launch(['--engine',state['engine'],'--provider',state['provider'],'--model',state.get('requested_model') or state['model'],
                          '--agent',state['agent'],'--save',options['save'],'--knowledge',state.get('knowledge_profile','explore'),
                          '--scope',scope,'--completion-policy',completion,
                          '--sim-assist' if options.get('sim_assist',False) else '--no-sim-assist',
                          '--prepared',str(directory),'--chapter',str(options['chapter']), '--effort',manual_effort or read_json(current/'metrics.json').get('effort',state['effort']),
                          '--live','--keep-obs-open','--playback','--continuous-music','--start-paused','--cutscene-mode',mode] +
                         capture_args + (['--create-save'] if options['create_save'] else ['--save-slot',str(options['save_slot'])])
                         + (['--profile', str(state['profile'])] if state.get('profile') else []) + callback_args)
