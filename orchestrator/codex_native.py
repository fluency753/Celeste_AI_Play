"""Adapt native Codex hooks to the same tool gate used by Claude Code."""
import asyncio
import math
import secrets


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

    Pre/Post adaptation owns timing and replay bookkeeping. Business rules belong
    to tool_gate.decide_tool, not to a second Codex-specific permission policy.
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
            if (getattr(runner, 'stop_requested', False) or not runner.turn_active or runner.turn_done.is_set() or not turn
                    or (runner.turn_id is not None and turn != runner.turn_id)):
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
        event_timing = getattr(runner, '_native_event_timing', False)
        if not event_timing:
            runner.metrics.add(tool_calls=1)
        from .tool_gate import decide_tool
        canonical = {'Bash': 'Bash', 'apply_patch': 'Write', 'view_image': 'Read'}[name]
        # PreToolUse additionalContext 是否进入模型无法确认：提醒不在这里确认送达，
        # 而由执行器经同轮 steer 投递，Codex 记入历史后才算收到（offer_native_reminders）。
        decision = await decide_tool(canonical, metrics=runner.metrics, session=session,
                                     reminders=False, execution_guard=turn_guard)
        if decision.get('decision') == 'allow':
            offer = getattr(runner, 'offer_native_reminders', None)
            if offer is not None:
                offer(turn)
            decision = {**decision, 'timeout_s': _timeout(runner.cfg, arguments)}
            detail = arguments.get('description') or arguments.get('command') or arguments.get('path') or ''
            if not event_timing:
                runner.metrics.tool_begin(ident, game_tool=False,
                                          label=name + (' · ' + ' '.join(str(detail).split())[:120] if detail else ''))
            if runner.playback and canonical == 'Bash':
                runner.playback.note_tool_use(ident, ident, 'Bash', arguments)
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
    if not getattr(runner, '_native_event_timing', False):
        runner.metrics.tool_end(ident)
    if runner.playback and call.get('canonical', call['name']) == 'Bash':
        runner.playback.note_tool_result(ident)
    notes = getattr(getattr(runner, 'native_session', runner.session), 'note_reminders', None)
    if observe_file and notes is not None:
        notes.observe_file()
    return True


NATIVE_ITEMS = {'commandExecution': 'Bash', 'fileChange': 'apply_patch', 'imageView': 'view_image'}
HOST_TOOLS = {**NATIVE_ITEMS, 'commandExecution': 'Shell', 'mcpToolCall': 'MCP', 'webSearch': 'web_search',
              'imageGeneration': 'image_generation', 'collabToolCall': '子代理',
              'collabAgentToolCall': '子代理', 'sleep': 'sleep'}


def time_native_item(runner, method, params):
    """Host app-server events own timing; these tools need not use our hooks."""
    turn = runner.turn_id or runner._starting_turn_id
    if not (runner.turn_active and turn and params.get('threadId') == runner.session_id
            and params.get('turnId') == turn and not runner.turn_done.is_set()):
        return
    item = params.get('item') or {}
    ident, name = item.get('id'), HOST_TOOLS.get(item.get('type'))
    if not isinstance(ident, str) or not ident or not name:
        return
    calls = runner._native_timed_items
    timing_id = f'native:{turn}:{ident}'
    if ident not in calls:
        if not runner.metrics.count_tool_in_turn():
            calls[ident] = None
            return
        if method == 'item/started':
            runner.metrics.tool_begin(timing_id, label=name, only_in_turn=True)
            calls[ident] = timing_id
            return
    if method == 'item/completed':
        if active := calls.get(ident):
            runner.metrics.tool_end(active)
        calls[ident] = None  # Ignore duplicate delivery and a late start.


def complete_native_item(runner, item):
    """item/completed is the reliable end of a native tool; it covers a lost or late Post receipt.

    Without it, planning playback keeps waiting for the program's result until
    the turn ends, and an action waiting behind it would be released then.
    """
    ident = item.get('id')
    call = runner.__dict__.get('_native_tool_calls', {}).get(ident) if isinstance(ident, str) else None
    if not call or call['name'] != NATIVE_ITEMS.get(item.get('type')):
        return False
    return finish_native_call(runner, ident)


def finish_native_tools(runner):
    """Balance timing if interruption/shutdown prevents native PostToolUse delivery."""
    if getattr(runner, '_native_event_timing', False):
        for call in runner._native_timed_items.values():
            if call:
                runner.metrics.tool_end(call)
        runner._native_timed_items.clear()
    for ident, call in runner.__dict__.get('_native_tool_calls', {}).items():
        if call['running']:
            call['running'] = False
            if not getattr(runner, '_native_event_timing', False):
                runner.metrics.tool_end(ident)
            if runner.playback and call.get('canonical', call['name']) == 'Bash':
                runner.playback.note_tool_result(ident)
