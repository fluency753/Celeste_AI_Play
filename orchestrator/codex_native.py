"""Adapt Codex native tool events and container gate receipts to one lifecycle."""
import asyncio
import math
import secrets

from .tool_facts import CODEX_NATIVE_ITEMS, native_shell_args, safe_text


def owns_active_turn(runner, thread, turn):
    return bool(runner.turn_active and not runner.turn_done.is_set() and runner.turn_id
                and runner.session_id and thread == runner.session_id and turn == runner.turn_id)


def _denied(reason):
    return {'decision': 'deny', 'reason': reason, 'context': ''}


def _timeout(cfg, arguments):
    """Same limits as Claude's Bash: no timeout uses the default, an explicit one is capped at the maximum."""
    from .agent import bash_limits_ms
    default, maximum = (value / 1000 for value in bash_limits_ms(cfg))
    requested = arguments.get('timeout_ms')
    if isinstance(requested, (int, float)) and not isinstance(requested, bool) and math.isfinite(requested) and requested > 0:
        return max(0.001, min(maximum, requested / 1000))
    return max(0.001, min(default, maximum))


async def native_tool_hook(runner, data):
    """Return a gate decision; execution and result delivery remain native Codex tools.

    Business rules belong to tool_gate.decide_tool. Hooks and app-server events
    refer to the same tool item, so either can supply a missing lifecycle event.
    """
    lock = runner.__dict__.setdefault('_native_hook_lock', asyncio.Lock())
    async with lock:
        token = data.get('token')
        if (not isinstance(token, str) or not getattr(runner, 'native_token', None)
                or not secrets.compare_digest(token, runner.native_token)):
            return _denied('原生工具门禁身份验证失败；本次未执行。')
        event, name = data.get('hook_event_name'), data.get('tool_name')
        ident = str(data.get('tool_use_id') or '')
        if event not in ('PreToolUse', 'PostToolUse') or name not in ('Bash', 'apply_patch', 'view_image') or not ident:
            return _denied('无效的原生工具门禁请求；本次未执行。')
        if data.get('session_id') != runner.session_id:
            return _denied('原生工具所属会话不匹配；本次未执行。')
        calls = runner.__dict__.setdefault('_native_tool_calls', {})
        previous = calls.get(ident)
        if previous and (previous['name'] != name or previous['turn'] != data.get('turn_id')):
            return _denied('工具回执与原请求不匹配；请核对状态。')
        if event == 'PostToolUse':
            finish_native_call(runner, ident)
            return {'decision': 'allow', 'reason': '', 'context': ''}
        turn = data.get('turn_id')
        def turn_guard():
            if getattr(runner, 'wall_budget_expired', lambda: False)():
                return '现实时间预算已用完，本次原生工具未执行。'
            goal = getattr(runner, 'native_goal', None)
            if goal is not None and not goal.allows_turn_tools():
                return '主控已暂停或停止原生续轮，本次原生工具未执行。'
            if getattr(runner, 'stop_requested', False) or not owns_active_turn(runner, data.get('session_id'), turn):
                return '发起此请求的轮次已结束，本次未执行；等待当前轮次的新指令。'
            return None

        if reason := turn_guard():
            return _denied(reason)
        session = getattr(runner, 'native_session', runner.session)
        if previous:
            # Revalidate protocol ownership before reusing an in-flight receipt.
            # A completed tool must never become a fresh execution authorization.
            if not previous['running']:
                if previous['decision'].get('decision') == 'allow':
                    return _denied('此工具调用已经执行完毕，不重复执行；请读取原结果。')
                return previous['decision']
            return previous['decision']
        arguments = data.get('tool_input') or {}
        if not isinstance(arguments, dict):
            return _denied('原生工具参数必须是对象；本次未执行。')
        if name == 'Bash' and not isinstance(arguments.get('command'), str):
            return _denied('原生 Shell 缺少 command；本次未执行。')
        if name == 'Bash':
            shell = arguments.get('shell')
            if shell is not None and shell not in ('/bin/bash', '/bin/sh', '/usr/bin/bash', '/usr/bin/sh'):
                return _denied('原生 Shell 只能使用受信的系统 shell；本次未执行。')
            if any(arguments.get(key) not in (None, False) for key in ('tty', 'pty')):
                return _denied('本次只开放受限时控制的前台程序，不支持 PTY；本次未执行。')
            if arguments.get('login') not in (None, False):
                return _denied('原生程序使用非登录 shell，请省略 login 或设为 false；本次未执行。')
        from .tool_gate import decide_tool
        canonical = {'Bash': 'Bash', 'apply_patch': 'Write', 'view_image': 'Read'}[name]
        # PreToolUse additionalContext 是否进入模型无法确认：提醒不在这里确认送达，
        # 而由执行器经同轮 steer 投递，Codex 记入历史后才算收到（offer_native_reminders）。
        decision = await decide_tool(canonical, metrics=runner.metrics, session=session,
                                     reminders=False, execution_guard=turn_guard)
        if decision.get('decision') == 'allow':
            decision = {**decision, 'timeout_s': _timeout(runner.cfg, arguments)}
            begin_native_item(runner, ident, HOOK_ITEMS[name], turn, description=arguments.get('description'),
                              detail=arguments.get('command') or arguments.get('path'))
        calls[ident] = {'name': name, 'turn': turn, 'decision': decision,
                        'canonical': canonical,
                        'input_keys': sorted(arguments),
                        'running': decision.get('decision') == 'allow'}
        # Keep in-flight calls, with a small retry window for completed requests.
        if len(calls) > 1024:
            for old in list(calls):
                if old != ident and not calls[old]['running']:
                    del calls[old]
                    if len(calls) <= 512:
                        break
        return decision


def finish_native_call(runner, ident, *, observe_file=True):
    """Close one running native call (Post receipt or its completion event); idempotent."""
    call = runner.__dict__.get('_native_tool_calls', {}).get(ident)
    if not call or not call['running']:
        return False
    call['running'] = False
    end_native_item(runner, ident, HOOK_ITEMS[call['name']], call['turn'], observe_file=observe_file)
    return True


HOOK_ITEMS = {'Bash': 'commandExecution', 'apply_patch': 'fileChange', 'view_image': 'imageView'}


def begin_native_item(runner, ident, kind, turn, *, description=None, detail=None):
    items = runner.__dict__.setdefault('_native_items', {})
    key = turn, ident
    if key in items:
        return
    items[key] = kind, True
    if runner.metrics.count_tool_in_turn():
        label = CODEX_NATIVE_ITEMS[kind]
        detail = description or detail
        if isinstance(detail, str) and detail.strip():
            label += ' · ' + safe_text(' '.join(detail.split()), 120)
        runner.metrics.tool_begin(ident, label=label, only_in_turn=True)
    if runner.playback and kind == 'commandExecution':
        args = {'description': safe_text(description, 80)} if description else {}
        runner.playback.note_tool_use(ident, ident, 'Bash', args)
    if offer := getattr(runner, 'offer_native_reminders', None):
        offer(turn)


def end_native_item(runner, ident, kind, turn, *, observe_file=True):
    items = runner.__dict__.setdefault('_native_items', {})
    key = turn, ident
    previous = items.get(key)
    if previous is None:
        items[key] = kind, False
        runner.metrics.count_tool_in_turn()
        return
    if previous != (kind, True):
        return
    items[key] = kind, False
    runner.metrics.tool_end(ident)
    if runner.playback and kind == 'commandExecution':
        runner.playback.note_tool_result(ident)
    notes = getattr(getattr(runner, 'native_session', runner.session), 'note_reminders', None)
    if observe_file and notes is not None:
        notes.observe_file()


def observe_native_item(runner, method, params):
    """Deduplicate both transports before feeding metrics, history and playback."""
    turn = params.get('turnId')
    if not owns_active_turn(runner, params.get('threadId'), turn):
        return
    item = params.get('item') or {}
    ident, kind = item.get('id'), item.get('type')
    if not isinstance(ident, str) or not ident or not isinstance(kind, str) or kind not in CODEX_NATIVE_ITEMS:
        return
    if method == 'item/started':
        detail = native_shell_args(item).get('command') if kind == 'commandExecution' else item.get('path')
        begin_native_item(runner, ident, kind, turn, description=item.get('description'), detail=detail)
        return False
    call = runner.__dict__.get('_native_tool_calls', {}).get(ident)
    if call and call['turn'] == turn and HOOK_ITEMS[call['name']] == kind:
        if finish_native_call(runner, ident):
            return True
    end_native_item(runner, ident, kind, turn)
    return False


def finish_native_tools(runner):
    """Balance timing if interruption/shutdown prevents native PostToolUse delivery."""
    for call in runner.__dict__.get('_native_tool_calls', {}).values():
        call['running'] = False
    items = runner.__dict__.get('_native_items', {})
    for (turn, ident), (kind, running) in items.items():
        if running:
            end_native_item(runner, ident, kind, turn, observe_file=False)
    items.clear()
