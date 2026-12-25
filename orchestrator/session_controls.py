"""Engine-independent HUD controls; protocol operations live in runner adapters.

Adapters provide _interrupt_user, _steer_user and _validate_effort. Game calls
share action_lock with this controller, so pause waits for the current call.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from dataclasses import dataclass

from .control import RunControl, control_database_busy, remaining_budget_minutes
from .button_prompts import notification
from .play_lifecycle import PlayLifecycle
from .token_drift import TOKEN_CHANGES, token_observe_notice
from .run_log import log_exception


def held_notes(owner):
    """这一轮结束前没再调用工具、还没送达的不打断留言（控制指令 note）：随下一轮消息送达，不再等工具调用。"""
    notes = getattr(owner, 'note_reminders', None)
    held = notes.withdraw_user_messages() if notes is not None else []
    for ident, _ in held:
        mark_note(owner, ident, '已随下一轮消息送达')
    return '\n\n'.join(text for _, text in held)


def map_decision(request, total):
    index = request['index']
    scope = f'第 {index + 1} 个目标' if index < total else '最终结算的越界恢复'
    label = f"{request['name']}（SID {request['map']['sid']}，mode {request['map']['mode']}）"
    if request['state'] == 'approved':
        return (f'用户批准了范围外地图的申请：{label}。放行仅适用于{scope}，含返回所属大厅的路线。'
                '若已进入下一目标，此授权已过期。')
    return f'用户拒绝了范围外地图的申请：{label}。这次申请没有扩大{scope}的放行范围。'


def mark_note(owner, ident, detail):
    control = getattr(owner, 'control', None)
    if control is not None:
        control.mark(int(ident) if str(ident).isdigit() else ident, 'submitted', detail)


@dataclass(frozen=True)
class RuntimeCapabilities:
    fast: bool = False
    live_steering: bool = False
    effort_levels: tuple[str, ...] | None = None


class SessionControls(PlayLifecycle):
    capabilities = RuntimeCapabilities()
    external_transport = False

    def _begin_model_turn(self, **timing):
        if (not self.chat_only and not self.paused and self.metrics.playing
                and not (self.token_drift is not None and self.token_drift.unknown)):
            from .pause_callback import owner
            owner(self.cfg, self.run_dir).resumed()
        if tracker := getattr(self, 'usage_tracker', None):
            tracker.begin_turn()
        # Chat keeps the game gate closed while model work is independently active.
        if self.chat_only:
            self.metrics.resume(quota=False)
        self.metrics.turn_begin(**timing)
        if self.chat_only:
            self.metrics.update(status='thinking')

    def _end_model_turn(self):
        self.metrics.turn_end()
        if self.chat_only and not getattr(self, 'quota_until', None):
            self.metrics.pause()
            self.metrics.update(status='chat_idle')

    def close_events(self):
        events = getattr(self, '_events', None)
        if events and not events.closed:
            events.close()

    def _init_controls(self, *, disabled=False, start_paused=False):
        if self.metrics.state.tool_calls is None:
            self.metrics.update(tool_calls=0)
        from .execution import workspace_capabilities
        from .note_reminders import NoteReminders
        readable = workspace_capabilities(self.cfg).workspace_read and not getattr(self, 'naming_only', False)
        workspace = getattr(self.session, 'workspace', None) if self.session is not None else None
        if readable and workspace is None:
            workspace = getattr(self.cfg, 'workspace_dir', None)
        self.note_reminders = NoteReminders(workspace if readable else None,
                                            lambda: getattr(self.cfg, 'notes_warn_percent', 60),
                                            None if getattr(self, 'naming_only', False)
                                            else getattr(self.cfg, '_user_note', None))
        self.host_memory = None
        limit = getattr(self.cfg, 'host_memory_limit_gb', None)
        if limit and readable and workspace is not None and workspace_capabilities(self.cfg).programs:
            from pathlib import Path
            from .host_memory import FILE_NAME, HostMemoryMonitor
            notes = self.note_reminders
            self.host_memory = HostMemoryMonitor(limit, Path(workspace) / 'game' / FILE_NAME,
                                                 lambda text: notes.system_message('host_memory', text))
        self.completed_preparation = False
        self.control = None if disabled else RunControl(self.run_dir)
        if self.control:
            permissions = self.control.action_permissions_preference()
            if permissions is not None:
                from .action_policy import ActionPermissions, configure
                configure(self.cfg, ActionPermissions.read(permissions))
            detour = self.control.detour_preference()
            if detour is not None:
                self.cfg.allow_detour = detour
        self.fast_mode = self.control.fast_preference() if self.control else None
        self.manual_effort = self.control.effort_preference() if self.control else None
        self.turn_fast = None
        self._fast_yield_requested = None
        self.stop_requested = False
        self.stop_reason = ""
        self.interrupted_for_resume = False
        self.parked_for_switch = False
        self.interrupt_ready = asyncio.Event()
        self.goal_finishing = False
        self.paused, self.turn_active, self.user_interrupted = start_paused or self.chat_only, False, False
        self.pending_messages = []
        self.resume_notice = ''
        self.action_lock = asyncio.Lock()
        self._wall_budget_lock = threading.Lock()
        self.pause_at, self.paused_seconds = None, 0.0
        self._deciding_map_entry, self._announced_map_requests = False, {}
        self._begin_tool_count()
        self.control_task = None
        self.heartbeat_task, self.pausing = None, False
        self.token_drift = None
        self._token_task, self._token_closing = None, False
        self._token_pause_serial = getattr(self.metrics, 'pause_serial', 0)
        self._token_event = asyncio.Event()
        if (getattr(self.cfg, 'token_drift', False) and self.session is not None
                and not self.chat_only and not getattr(self, 'prepare_only', False)):
            from pathlib import Path
            from .token_drift import TokenDrift
            previous = getattr(self.metrics.state, 'resumed_from', None)
            self.token_drift = TokenDrift(self.run_dir / 'token_drift.json', self.metrics,
                self.cfg.tokens_per_frame, Path(previous) / 'token_drift.json' if previous else None,
                menu_context=self._token_menu_active())
            invalid = (getattr(self.session, 'token_menu', None) is not None and self.session.token_menu.state
                       and self.session.token_menu.state.get('invalid'))
            if invalid:
                self._drop_token_menu_debt(invalid)
            if not self.metrics.playing:
                self.token_drift.exclude_window('preparation')
            self.session.token_guard = self._token_motion_eligible
            self.session.flush_token_drift = self._flush_token_drift_locked
            self.session.token_debt_pending = lambda: self.token_drift.deferred
            loop = asyncio.get_running_loop()
            self.session.token_boundary_wake = lambda: loop.call_soon_threadsafe(self._token_event.set)
        if self.session is not None:
            self.session.note_reminders = self.note_reminders
            if not self.chat_only:
                self.session.map_decision_sink = self._notify_map_decision
            self.session.control_guard = self._game_guard
            self.session.tool_guard = self._tool_guard
            self.session.request_pause = self._agent_pause
            self.session.effort_policy = self._agent_effort_policy
            self.session.effort_levels = lambda: self._effort_status()['effort_levels'] or []

    def _token_account_eligible(self):
        return bool(self.token_drift is not None and not self._token_closing
                    and not self._game_guard()
                    and self.metrics.playing and self.metrics._pause_start is None
                    and not self.metrics.state.network_retrying
                    and not getattr(self, 'net_down_since', None)
                    and not self.token_drift.unknown
                    and not getattr(self.session, 'reload_observation_required', False))

    def _token_motion_eligible(self):
        if not self._token_account_eligible():
            return False
        if not getattr(self.session, 'token_observation_required', False):
            return True
        obs = self.session.last_obs or {}
        return self.session.token_after_death(obs) and (self.session.token_playable(obs) or self.session.token_death_recovering(obs))

    def _token_menu_active(self):
        menu = getattr(self.session, 'token_menu', None)
        return menu is not None and menu.state is not None

    def _token_outside_level(self):
        """Left the level through the menu (map, chapter select, loading): only in-level time is charged."""
        menu = getattr(self.session, 'token_menu', None)
        return bool(menu is not None and menu.state is not None and menu.state.get('stage') == 'navigation')

    def _token_epoch(self):
        obs = getattr(self.session, 'last_obs', None) or {}
        level = obs.get('level') or {}
        # Tool observation revisions also change at death/recovery in the
        # same room. Credit remains valid there and is settled with empty input.
        return (getattr(self.session, 'game_process_id', None), getattr(self.session, 'reload_epoch', 0),
                (obs.get('save') or {}).get('slot', getattr(self.cfg, 'save_slot', None)),
                level.get('sid'), level.get('side') or 'A', level.get('room'))

    def _record_output_usage(self, total, latest, *, turn_allowed=True):
        if self.token_drift is None:
            return
        self._sync_token_pause()
        outside = self._token_outside_level()
        deferred = self._token_menu_active() and not outside
        if deferred:
            self.token_drift.defer_pending()
        game_eligible = not outside and (self._token_account_eligible() if deferred else self._token_motion_eligible())
        eligible = game_eligible and self.turn_active and turn_allowed and not self.metrics.compacting
        # A rejected turn's usage can arrive after turn/completed. It cannot
        # cancel earlier credit that the game can still accept.
        preserve = game_eligible and (not turn_allowed or (self.turn_active and self.metrics.compacting))
        self.token_drift.receive(total, latest, f'{self.cfg.engine}:{self.session_id}', eligible,
                                 self._token_epoch(), deferred=deferred, preserve_pending=preserve)
        if self.token_drift.pending or self.token_drift.deferred:
            self._token_event.set()

    def _exclude_token_window(self, reason, *, discard=True):
        if self.token_drift is not None:
            self.token_drift.exclude_window(reason, discard=discard)

    def _sync_token_pause(self):
        serial = getattr(self.metrics, 'pause_serial', 0)
        if serial != self._token_pause_serial:
            self._exclude_token_window('pause_window')
            self._token_pause_serial = serial

    def _start_token_worker(self):
        if self.token_drift is None:
            return
        if self.token_drift.unknown:
            self.paused = True
            self.metrics.pause()
            self.metrics.update(status='paused')
            self._public_message('token-unknown', '上次 Token 推进的执行范围未确认，游戏保持暂停；请核验账本，不要重发该批输入。')
            self._failure_callback('Token 推进存在未确认批次', category='token_advance')
        self._token_task = asyncio.create_task(self._token_worker())

    async def _finish_token_worker(self):
        if self.token_drift is not None and self._token_menu_active():
            self.token_drift.defer_pending()
        self._token_closing = True
        if self.token_drift is None:
            return
        self.session._token_cancel.set()
        self._token_event.set()
        task = self._token_task
        cancelled = False
        if task is not None:
            # A to_thread call cannot be cancelled safely. Keep the connection
            # and action ownership until its result has been committed/marked unknown.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
                    continue
            task.result()
        async def finalize():
            async with self.action_lock:
                tool_lock = getattr(self.session, 'tool_lock', None)
                async def settle_queue():
                    if self._token_menu_active():
                        self.token_drift.defer_pending()
                    self.token_drift.discard('runner_finished')
                if tool_lock is not None and tool_lock is not self.action_lock:
                    async with tool_lock:
                        await settle_queue()
                else:
                    await settle_queue()
        finalizer = asyncio.create_task(finalize())
        while not finalizer.done():
            try:
                await asyncio.shield(finalizer)
            except asyncio.CancelledError:
                cancelled = True
        finalizer.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _token_worker(self):
        while not self._token_closing:
            await self._token_event.wait()
            self._token_event.clear()
            if self._token_closing:
                return
            try:
                async with self.action_lock:
                    tool_lock = getattr(self.session, 'tool_lock', None)
                    if tool_lock is not None and tool_lock is not self.action_lock:
                        async with tool_lock:
                            await self._flush_token_drift_locked()
                    else:
                        await self._flush_token_drift_locked()
            except Exception as error:
                log_exception('[token] 推进失败，保持暂停', error)
                self.paused = True
                self.metrics.pause()
                self.metrics.update(status='paused')
                self._failure_callback(str(error), category='token_advance', error=error)
                self._public_message('token-error', f'Token 推进未完成，游戏保持暂停：{error}。'
                                     '账本 token_drift.json 位于主控运行目录，需要主控维护核验，不自动重放。')
                # Unknown batches stay ineligible; retain the consumer for
                # recoverable pre-execution failures after user inspection.
                continue

    def _offer_token_change(self, origin_turn, epoch):
        """Executors without live steering deliver this via the next tool or turn."""

    def _drop_token_menu_debt(self, reason):
        """Game restarted or pause context no longer matches: drop the owed frames and the context."""
        frames = self.token_drift.drop_deferred(reason)
        menu = getattr(self.session, 'token_menu', None)
        if menu is not None and menu.state is not None:
            menu.clear()
        if not frames:
            return
        note = (f'暂停前的按键无法确认（{reason}），暂停期间累计的 {frames} 帧待补推进已作废，'
                '不补发旧按键；之后的 Token 推进照常。')
        self.session.token_menu_notice = note
        print(f'[token] {note}', flush=True)
        try:
            from .telemetry import publish
            publish(self.run_dir, f'system:token-menu-drop:{self.token_drift.state["batch_id"]}:{int(time.time())}',
                    note, role='system', kind='系统')
        except OSError:
            pass

    async def _flush_token_drift_locked(self):
        """The caller owns both existing async game locks; never reacquire them."""
        ledger = self.token_drift
        if ledger is None:
            return
        self._sync_token_pause()
        if self._token_outside_level():
            ledger.discard('outside_level')   # Owed in-level frames wait for the next level.
            return
        if self._token_menu_active():
            ledger.defer_pending()
        while ledger.pending or ledger.deferred:
            if not self._token_account_eligible():
                ledger.exclude_window('control_state_changed')
                return
            deferred = bool(ledger.deferred)
            if not self._token_motion_eligible():
                if not deferred:
                    ledger.exclude_window('control_state_changed')
                return
            before = getattr(self.session, 'last_obs', None) or {}
            menu = getattr(self.session, 'token_menu', None)
            if (self._token_menu_active() and not self.session.token_playable(before)
                    and not self.session.token_death_recovering(before)):
                return
            if deferred:
                try:
                    if menu is None:
                        raise ValueError('暂停待补推进的按键快照缺失')
                    menu.held(before)  # Validate before committing an input batch.
                except ValueError as error:
                    # Never replay unconfirmed keys; without a confirmed source the
                    # owed frames have no input to replay, so they are dropped.
                    self._drop_token_menu_debt(str(error))
                    continue
            frames = ledger.begin(self._token_epoch(), {'frame': before.get('frame'), 'epoch': self._token_epoch()},
                                  deferred=deferred)
            if frames is None:
                return
            origin_turn = getattr(self, 'turn_id', None)
            worker = asyncio.create_task(asyncio.to_thread(self.session.token_frame_step, frames,
                                                          **({'deferred': True} if deferred else {})))
            try:
                try:
                    result = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    self.session._token_cancel.set()
                    while not worker.done():
                        try:
                            await asyncio.shield(worker)
                        except asyncio.CancelledError:
                            continue
                    result = worker.result()
                    ledger.commit(result)
                    raise
                ledger.commit(result)
            except Exception as error:
                ledger.fail(error)
                self.paused = True
                self.metrics.pause()
                self.session.token_observation_required = True
                self._failure_callback(str(error), category='token_advance', error=error)
                raise
            if not self._token_closing and self._token_account_eligible():
                self.metrics.update(status='tool' if self.metrics._tools else 'thinking')
            if result.get('stop') != 'done' or not result.get('consumed'):
                if change := TOKEN_CHANGES.get(result.get('stop')):
                    after = result['after']
                    place = f'，新房间 {after["room"]}' if result['stop'] == 'room' and after.get('room') else ''
                    notice = (f'角色已通过 Token 空输入推进完成重生并恢复控制（帧 {after["frame"]}）'
                              if result['stop'] == 'controllable' and result.get('continue_neutral') else
                              f'Token 推进触发{change}（帧 {after["frame"]}{place}）')
                    self.session.token_change_notice = notice
                    try:
                        from .telemetry import publish
                        publish(self.run_dir, f'system:token-change:{ledger.state["batch_id"]}',
                                notice, role='system', kind='系统')
                    except OSError as error:
                        print(f'[token] 变化通知未写入 HUD：{error}', flush=True)
                    if not self._token_closing:
                        self._offer_token_change(origin_turn, self.session.token_motion_epoch)
                if not result.get('continue_neutral') or not result.get('consumed'):
                    return
        if self._token_menu_active() and not ledger.deferred and self.session.token_playable(self.session.last_obs or {}):
            self.session.token_menu.clear()

    async def _agent_effort_policy(self, value):
        from .game_policy import effort_denial
        if note := effort_denial(self, value):
            raise ValueError(note)
        return await self._validate_effort(value)

    def _public_message(self, ident, text, *, wall=None):
        from .telemetry import publish
        if text.strip():
            publish(self.run_dir, 'public:' + str(ident), text, wall=wall)
            if self.control:
                self.control.reply(str(ident), text)

    def _notes_window(self):
        from .model_profile import model_context_limit
        windows = [w for w in (self.metrics.state.context_window, model_context_limit(getattr(self, 'cfg', None))) if w]
        return min(windows) if windows else None

    def _notes_usage(self):
        notes = getattr(self, 'note_reminders', None)
        if notes is not None:
            notes.usage(self.metrics.state.context_tokens, self._notes_window())

    def _notes_response(self, response):
        notes = getattr(self, 'note_reminders', None)
        text = notes.take() if notes is not None else ''
        if text:
            response['contentItems'].append({'type': 'inputText', 'text': text})
        return response

    def _public_compaction(self, ident, *, completed=False, reminder_key=None, wall=None):
        """ident：历史里这次压缩的编号（开始与完成用同一个，完成时替换"正在压缩"那一条）；
        reminder_key：笔记、指南与留言提醒按它去重（Claude Code 的 compact_boundary 带 uuid），不给时用 ident。"""
        self.metrics.set_compacting(not completed)
        if not completed and self.token_drift is not None:
            self._exclude_token_window('compacting', discard=False)
        notes = getattr(self, 'note_reminders', None)
        resend = False
        if completed and notes is not None and not self.external_transport:
            resend = notes.compacted(ident if reminder_key is None else reminder_key,
                                     guide=getattr(self, '_guide_reading', None))
        from .telemetry import publish
        done = '上下文压缩完成。' + ('局间留言原文会在智能体压缩后的第一次工具调用时重发给它。' if resend else '')
        publish(self.run_dir, 'system:compaction:' + str(ident),
                done if completed else '正在压缩上下文，完成后继续处理对话…',
                role='system', kind='系统', wall=wall)

    def _game_guard(self):
        return self._tool_guard('act')

    def _tool_guard(self, name, arguments=None):
        from .game_policy import denial
        return denial(self, name, arguments)

    def _turn_message(self, fallback, rows, *, opening=False, retain_fallback=False, context=''):
        """Choose one lifecycle instruction, keeping user input and separate control facts."""
        supplied = '\n\n'.join(row['text'] for row in rows)
        notice, self.resume_notice = self.resume_notice, ''
        if opening:
            goals = getattr(self.session, 'goals', None)
            goal = goals.snapshot() if goals is not None else None
            facts = ''
            if goal and goal['active'] and getattr(self, 'announce_goal', True):
                from .goals import describe_goal
                facts = '（主控）当前已登记的试玩目标：' + describe_goal(goal) + '。'
                if goal['conditions']:
                    facts += ('自动停止条件将在首次进入关卡后启用，由主控核验。' if goal.get('awaiting_entry')
                              else '自动停止条件由主控核验。')
            parts = [fallback, facts, supplied]
        elif retain_fallback:
            parts = [fallback, supplied]
        elif notice:
            parts = [supplied, notice]
        else:
            parts = [supplied or fallback]
        return '\n\n'.join(part for part in [context, *parts, held_notes(self), token_observe_notice(self.session)] if part)

    def _mark_delivered_notes(self):
        notes = getattr(self, 'note_reminders', None)
        for ident in (notes.take_delivered() if notes is not None else ()):
            mark_note(self, ident, '已随工具结果送达（未打断当前操作）')

    async def _stopped_reason(self):
        if self.interrupted_for_resume:
            await self.interrupt_ready.wait()
        return self.stop_reason or "聊天会话切换"

    def _goal_report_grace(self):
        accepted = getattr(self.session, 'goal_reported_at', None)
        # Allow the acceptance to reach the originating turn before closing the executor.
        return max(0, 15 - (time.monotonic() - accepted)) if accepted is not None else None

    def _failure_callback(self, reason, *, kind='error', category=None, error=None, outcome='paused'):
        if (getattr(self, 'prepare_only', False) or self.chat_only
                or not getattr(self.cfg, 'pause_callback_command', '')):
            return
        try:
            from .pause_callback import owner
            metrics = self.metrics.state
            owner(self.cfg, self.run_dir).notify(reason, kind=kind, category=category, error=error,
                outcome=outcome, agent=self.cfg.agent, model=getattr(metrics, 'model', None),
                session_id=getattr(self, 'session_id', None), chapter=getattr(metrics, 'chapter', None),
                room=getattr(metrics, 'room', None))
        except Exception as exc:
            log_exception('[callback] 通知失败，原暂停不变', exc)

    def _agent_pause(self, reason, *, kind='blockage', category=None, error=None):
        """智能体用 stop_run 报告任务阻塞（在工具线程里调用）：与用户在 HUD 暂停相同，试玩暂停、章节内保持冻结，菜单正常运行，
        由用户在 HUD 继续或停止；只是不打断当前轮（工具结果已让智能体结束本轮）。kind 为 None 时仅暂停，不触发故障回调。"""
        if getattr(self, 'prepare_only', False) or self.chat_only:
            return False
        self.paused = True
        if self.pause_at is None:
            self.pause_at = time.monotonic()
            self.metrics.pause()
        self.metrics.update(status='paused')
        report = getattr(self.session, 'agent_stop', None) or {}
        if kind is not None:
            self._failure_callback(reason, kind=kind, category=category or report.get('category'), error=error)
        return True

    def _workspace_notice(self):
        from .execution import workspace_capabilities
        caps = workspace_capabilities(self.cfg)
        facts = ''
        if caps.workspace_read:
            facts += '可以按用户要求读取、查找工作区文件。'
        if caps.workspace_write:
            facts += '可以编辑工作区文件。'
        if caps.programs:
            facts += '工作区程序可按要求运行，继续遵守沙箱和单次时限。'
        if not caps.workspace_read:
            facts += '当前执行环境没有工作区工具通道，只能依据已有对话回复。'
        return facts

    def _paused_notice(self):
        facts = '试玩仍处于用户暂停状态。不观察、推进或操作游戏，不请求在线模拟预测。'
        facts += self._workspace_notice()
        return notification('paused', facts=facts, cfg=self.cfg)

    def _host_memory_tick(self):
        monitor = getattr(self, 'host_memory', None)
        if monitor is None:
            return
        try:
            monitor.tick()
        except Exception as error:  # 本机内存只是参考信息，读写失败不影响心跳
            log_exception('本机内存', error, stack=False)

    async def _heartbeat(self):
        while True:
            self._host_memory_tick()
            self.metrics.refresh_wall_budget()
            self._publish_control_state()
            await asyncio.sleep(.5)

    def _publish_control_state(self):
        self.control.heartbeat(skip_busy=True, paused=self.paused and not self.pausing,
            phase="pausing" if self.pausing else "chatting" if self.turn_active else "idle",
            session_id=self.session_id, chat_only=self.chat_only, note_control=not self.external_transport,
            wall_budget_control=self._can_adjust_wall_budget(),
            **self._fast_status(), **self._effort_status(), **self._goal_status(), **self._cutscene_status(),
            **self._chapter_status(), **self._sim_status(), **self._act_limit_status(), **self._chapter_reset_status(),
            **self._detour_status(), **self._bridge_reload_status(), **self._playback_status())

    def _applied_control(self, row, note, status):
        if self.external_transport:
            self.control.mark(row['id'], 'submitted', status)
        else:
            self.pending_messages.append({**row, 'text': note})
            self.control.mark(row['id'], 'waiting', status + '，正在通知 agent')

    def _restore_map_decisions(self):
        # The exclusive Codex runner exists before the game and task are attached.
        # Restore after connect, before controls can accept new decisions.
        if not self.chat_only and (task := getattr(self.session, 'map_task', None)):
            for request in task.decision_history():
                self._notify_map_decision(request, history=True)

    def _notify_map_decision(self, request, *, history=False):
        if self.external_transport:
            return  # The desktop polls the saved decision instead of accepting turn input.
        facts = map_decision(request, len(self.session.map_task.goals))
        if history:
            facts = '续跑时核对当前目标的历史决定。' + facts
        self.note_reminders.system_message('map_task_entry:' + request['id'],
            notification('map_task_entry', facts=facts, cfg=self.cfg))

    def _resume_play(self):
        was_paused = self.paused
        if not getattr(self, 'model_waiting', False):
            self._release_play_time()
        self.paused = False
        if was_paused:
            from .pause_callback import owner
            owner(self.cfg, self.run_dir).resumed()
            if not self.external_transport:
                facts = ('用户已恢复试玩；默认 observe 会显示当前和后续地图目标。'
                         if getattr(self.session, 'map_task', None)
                         else '用户已恢复试玩；任务范围、权限和停止条件未改变。')
                self.resume_notice = notification('resume', facts=facts, cfg=self.cfg)

    async def _resume_control(self, row):
        self._resume_play()
        self.control.mark(row['id'], 'submitted', '已继续试玩')

    def _can_adjust_wall_budget(self):
        return (self.session is not None and not self._play_stop_requested() and not self.chat_only
                and not getattr(self, 'prepare_only', False) and not getattr(self, 'naming_only', False)
                and not getattr(self, '_budget_expired', False)
                and not getattr(self, 'budget_reached', False) and self._play_budget_remaining() > 0)

    def _adjust_wall_budget(self, row):
        remaining = remaining_budget_minutes(row['text'])
        detail = f'剩余现实预算已设为 {remaining:g} 分钟'
        with self._wall_budget_lock:
            if not self._can_adjust_wall_budget():
                raise ValueError('当前试玩不能调整现实预算')
            total_minutes = self.metrics.elapsed() / 60 + remaining
            if not self.control.apply_wall_budget(row['id'], total_minutes, detail):
                return
            self.cfg.max_minutes = total_minutes
        self.metrics.update_wall_budget(self.cfg.budget_seconds)

    def _append_map_goal(self, row):
        try:
            request = json.loads(row['text'])
            self.session.append_map_goal(request['goal'], request['expected_total'])
        except Exception as exc:
            self.control.mark(row['id'], 'error', str(exc))
        else:
            self.control.mark(row['id'], 'submitted', '已追加地图目标')

    async def _controls(self):
        map_append = None
        try:
            while True:
                if map_append is not None and map_append.done():
                    await map_append
                    map_append = None
                await self._check_goal()
                for row in self.control.pending(skip_busy=True):
                    try:
                        if self.external_transport and row['kind'] in {'message', 'note', 'effort'}:
                            raise ValueError('请在已绑定的桌面会话中发送消息或调整推理强度')
                        if row['kind'] == 'wall_budget':
                            self._adjust_wall_budget(row)
                        elif row["kind"] in {"goal", "goal_clear", "stop"}:
                            if self.session is None or self.session.done:
                                raise ValueError("当前未在试玩，不能修改停止目标")
                            if row["kind"] == "stop":
                                self.session.goals.stop_now()
                                await self._check_goal()
                                self.control.mark(row["id"], "submitted", "已停止游戏，正在保存录像")
                            else:
                                if getattr(self.session, 'map_task', None):
                                    raise ValueError('地图任务使用原生目标条件')
                                if row["kind"] == "goal_clear":
                                    self.session.goals.clear()
                                    note = notification('goal_clear', facts="用户已清除自定义目标及停止条件，撤回先前自定义要求；保留主控最初指定的章节范围。", cfg=self.cfg)
                                else:
                                    goal = json.loads(row["text"])
                                    await asyncio.to_thread(self.session.set_goal, goal)
                                    from .goals import describe_goal
                                    note = notification('goal', facts="用户更新了目标：" + describe_goal(goal) + "。停止条件由主控核验。", cfg=self.cfg)
                                await self._check_goal()
                                if not self.session.done:
                                    self._applied_control(row, note, '目标已生效')
                                else:
                                    self.control.mark(row["id"], "submitted", "目标条件已满足，正在保存录像")
                        elif row["kind"] == "map_task_append":
                            if self.session is None or self.chat_only or self.stop_requested or self.goal_finishing:
                                raise ValueError('当前没有进行中的地图任务')
                            if map_append is None and self.control.begin_map_append(row['id']):
                                # Waiting for the game lock must not delay stop or pause controls.
                                map_append = asyncio.create_task(asyncio.to_thread(self._append_map_goal, row))
                        elif row["kind"] == "map_task_entry":
                            if self.session is None or not getattr(self.session, 'map_task', None):
                                raise ValueError('当前没有进行中的地图任务')
                            request = json.loads(row['text'])
                            self._deciding_map_entry = True     # 结果排进通知之前，等着的会话先不续轮
                            try:
                                await asyncio.to_thread(self.session.resolve_map_entry, request['id'], request['approve'])
                            except (OSError, RuntimeError) as exc:
                                saved = next((r for r in self.session.map_task.unsynced_decisions()
                                              if r['id'] == request['id']), None)
                                if not saved:
                                    raise
                                label = '批准' if request['approve'] else '拒绝'
                                text = (f"已保存用户{label} {saved['map']['sid']}（mode {saved['map']['mode']}）的决定，"
                                        "尚未确认桥接同步。可重试同步，确认前请勿尝试入场。")
                                if not self.external_transport:
                                    self.note_reminders.system_message('map_task_entry:' + request['id'], text)
                                raise RuntimeError(f'{text} {exc}') from exc
                            finally:
                                self._deciding_map_entry = False
                            self.control.mark(row['id'], 'submitted', '已批准地图申请' if request['approve'] else '已拒绝地图申请')
                        elif row["kind"] == "chapters":
                            if self.session is None or self.session.done or self.chat_only:
                                raise ValueError("当前没有在试玩，不能改章节")
                            data = json.loads(row["text"])
                            if "segments" in data:
                                note = await asyncio.to_thread(self.session.set_plan, data["segments"])
                            else:
                                note = await asyncio.to_thread(self.session.set_chapter_queue, data.get("queue", []))
                            self._applied_control(row, notification('chapters', facts=note, cfg=self.cfg),
                                                  '要通关的范围已更新')
                        elif row['kind'] == 'bridge_reload':
                            await self._reload_bridge(row)
                        elif row['kind'] in {'chapter_reset', 'action_permissions'}:
                            if self.session is None or self.session.done or self.chat_only:
                                raise ValueError('当前没有在试玩，不能改章节重置策略')
                            if row['kind'] == 'action_permissions' and not self._chapter_reset_status()['action_policy_supported']:
                                raise ValueError('当前会话未加载新版操作策略，不能独立修改权限')
                            from .action_policy import ActionPermissions, configure, full_control, permissions_for
                            if full_control(self.cfg):
                                raise ValueError('速通模式固定开放全部游戏操作（重启章节、返回地图、保存并退出），不能单独修改')
                            permissions = (ActionPermissions.legacy(row['text'] == 'allow') if row['kind'] == 'chapter_reset'
                                           else permissions_for(self.cfg).update(json.loads(row['text'])))
                            if all(permissions.snapshot().values()) and not getattr(self.session, 'settings_menu_guard_supported', False):
                                raise ValueError('三项权限全部允许需要桥接 1.18.0 的设置菜单拦截（选项、Mod 选项）；请先更新桥接')
                            from .detour import enabled as detour_enabled
                            if detour_enabled(self.cfg) and not permissions.return_to_map:
                                raise ValueError('计划外地图开着时必须允许返回地图；要禁止返回地图，请先关闭计划外地图')
                            async with self.action_lock:
                                self.control.set_action_permissions(permissions.snapshot())
                                configure(self.cfg, permissions)
                                configure(self.session.cfg, permissions)
                            note = notification('action_permissions', facts='用户更新了' + permissions.instructions(experiments=getattr(self.session.cfg, 'play_scope', 'chapter') == 'visited'), cfg=self.cfg)
                            self._applied_control(row, note, '章节重置策略已生效')
                        elif row['kind'] == 'detour':
                            if not self._detour_status()['detour_control']:
                                raise ValueError('当前没有在单章或顺序范围内试玩，或会话未加载新版操作策略，不能修改计划外地图许可')
                            allowed = row['text'] == 'on'
                            if allowed and not getattr(self.session, 'map_entry_set_supported', False):
                                raise ValueError('计划外地图需要桥接 1.10.0 的地图集合门禁，请更新桥接后再开启')
                            from .action_policy import configure, permissions_for
                            from .detour import notice
                            permissions_note = ''
                            async with self.action_lock:    # 与权限相同：只在动作之间生效，正在执行的动作沿用原门禁
                                permissions = permissions_for(self.cfg)
                                if allowed and not permissions.return_to_map:
                                    # 开启时一并允许暂停菜单的"返回地图"，其他两项不变
                                    permissions = permissions.update({'return_to_map': True})
                                    self.control.set_action_permissions(permissions.snapshot())
                                    configure(self.cfg, permissions)
                                    configure(self.session.cfg, permissions)
                                    permissions_note = '同时开启了返回地图权限。' + permissions.instructions()
                                self.control.set_detour(allowed)
                                self.cfg.allow_detour = self.session.cfg.allow_detour = allowed
                            note = notification('action_permissions', facts=notice(self.session.cfg, allowed, permissions_note, travel=bool(getattr(self.session, 'travel_tool', False))), cfg=self.cfg)
                            self._applied_control(row, note, '计划外地图许可已生效')
                        elif row['kind'] == 'playback':
                            if not self._playback_status()['playback_control']:
                                raise ValueError('当前没有可切换的规划回放')
                            note = await asyncio.to_thread(self.session.update_playback, row['text'] == 'on')
                            self.control.mark(row['id'], 'submitted', note)
                        elif row['kind'] == 'act_limit':
                            if not self._act_limit_status()['act_limit_control']:
                                raise ValueError('当前没有在试玩，不能修改动作帧数上限')
                            async with self.action_lock:
                                snapshot = await asyncio.to_thread(self.session.update_act_limit, json.loads(row['text']))
                                setattr(self.cfg, snapshot['key'], snapshot['frames'])
                                self.cfg.tuning = dict(self.session.cfg.tuning)
                            self.control.mark(row['id'], 'submitted', '动作帧数上限已生效，无需重启主控或录制')
                            if snapshot['changed'] and not self.external_transport:
                                self.pending_messages.append({**row, 'next_turn': True,
                                    'text': notification('act_limit', facts=f"单次 act 帧数范围：{snapshot['min_frames']}～{snapshot['frames']} 帧，配置项 {snapshot['key']}。"
                                                         '新范围优先于旧工具说明中的数字；自写推演和模拟额度未改变。', cfg=self.cfg)})
                        elif row['kind'] == 'sim_update':
                            if not self._sim_status()['sim_control']:
                                raise ValueError('当前主控未开启有限模拟辅助，不能在线修改推演设置')
                            async with self.action_lock:
                                snapshot = await asyncio.to_thread(self.session.update_simulation, json.loads(row['text']))
                            self.control.mark(row['id'], 'submitted', '推演设置已生效，无需重启主控或录制')
                            # 只是通知：不能向进行中的一轮追加输入的执行器（Claude）不为它打断，下一轮带上
                            self.pending_messages.append({**row, 'next_turn': True, 'text': notification('sim_update', facts='用户已实时更新推演设置：' + snapshot['rules'] +
                                f"当前余额{snapshot['balance']}。新规则从下一次推演生效。", cfg=self.cfg)})
                        elif row["kind"] == "message":
                            self.pending_messages.append(row)
                            self.control.mark(row["id"], "waiting", "等待提交给当前会话")
                        elif row["kind"] == "note":
                            # 不打断：不中断当前这一轮、不打断前台命令，随下一次工具调用的结果送达
                            self.note_reminders.user_message(row["id"], row["text"])
                            self.control.mark(row["id"], "waiting", "等待随智能体下一次工具调用送达（不打断当前操作）")
                        elif row["kind"] == "park":
                            if not self._can_park():
                                raise ValueError("请先暂停试玩、等当前轮次结束，并确认使用了独立存档槽")
                            async with self.action_lock:
                                obs = (await asyncio.to_thread(self.session.bridge_call, "observe",
                                                               image=False, entities=False, tiles=False))["obs"]
                                from .parked_run import stable_menu
                                if not stable_menu(obs):
                                    raise ValueError("请切到 智能体自理模式并允许保存退出，让 player 原生保存退出到菜单后再暂停并挂起")
                                self.stop_reason = "挂起以切换工作区"
                                self.parked_frame = obs['frame']
                                self.parked_for_switch = True
                                self.stop_requested = True
                                ending = "App Server" if getattr(self.cfg, 'engine', None) == 'codex' else "Claude Code 会话"
                                self.control.mark(row["id"], "submitted", f"正在结束 {ending}、保存录像并交还游戏")
                            return
                        elif row["kind"] == "interrupt":
                            # 显式中断独立于普通停止；收尾时保留接管，可 --resume 接着玩。
                            if not getattr(self, "supports_interrupt", False):
                                raise ValueError("当前执行器不支持中断后续跑，请用“停止并保存”")
                            if self.chat_only or self.session is None or self.session.done:
                                raise ValueError("当前没有在试玩")
                            self.stop_reason = "用户中断（章节内保持冻结，菜单正常运行，可续跑）"
                            self.interrupted_for_resume = True
                            self.stop_requested = True
                            try:
                                await self._interrupt_user()
                                async with self.action_lock:   # 正在执行的动作先走完，游戏停在动作之间
                                    if self.session.done:
                                        self.interrupted_for_resume = False
                                        self.stop_reason = self.session.done_reason
                                        raise ValueError("本次试玩已结束，中断请求未生效")
                                self.control.mark(row["id"], "submitted", "正在结束本次运行，章节内保持冻结，菜单正常运行")
                            finally:
                                self.interrupt_ready.set()
                        elif row["kind"] == "detach":
                            if not self.chat_only:
                                raise ValueError("试玩期间不能切走会话")
                            self.stop_requested = True
                            await self._interrupt_user()
                            self.control.mark(row["id"], "submitted", "聊天会话已释放")
                        elif row["kind"] == "fast":
                            if not self.capabilities.fast:
                                raise ValueError("当前执行器不支持 Fast")
                            self.fast_mode = row["text"] == "on"
                            self.control.set_fast(self.fast_mode)
                            self.control.mark(row["id"], "submitted", "Fast 设置已保存，等待模型换轮" if self.turn_active else "Fast 设置已保存，下次模型请求生效")
                        elif row['kind']=='cutscene_mode':
                            if getattr(self.session, 'map_task', None):
                                raise ValueError('地图任务由 Player 操作剧情与路线')
                            if row['text'] == 'agent' and not getattr(self.session, 'cutscene_tool', True):
                                raise ValueError('本次运行没有开放剧情工具，继续由主控托管')
                            if row['text'] == 'agent' and not getattr(self.session, 'story_input_supported', True):
                                raise ValueError('智能体自理模式需要桥接 Mod 1.0.4 或更新版本（按输入节点交接剧情），请更新桥接后重启游戏')
                            if row['text'] == 'auto' and (getattr(self.cfg, 'play_scope', 'chapter') == 'visited' or getattr(self.cfg, 'completion_policy', 'stop') == 'continue'):
                                raise ValueError('自由探索或通关后继续由智能体操作结算与选章，不能切换为主控托管模式')
                            self.cfg.cutscene_mode=row['text']
                            self.control.set_cutscene_mode(row['text'])
                            self.control.mark(row['id'],'submitted','导航与剧情模式已更新，当前菜单操作完成后生效')
                            if self.session is not None:
                                self.session.cfg.cutscene_mode=row['text']
                                if not self.external_transport:
                                    label = '智能体自理' if row['text'] == 'agent' else '主控托管'
                                    facts = f'用户将导航与剧情切换为「{label}」。'
                                    if row['text'] == 'agent':
                                        facts += '自行决定观看、推进、选择选项或跳过。用 choose 明确选择对白选项。'
                                    self.pending_messages.append({**row,'text':notification('cutscene_mode', facts=facts, cfg=self.cfg)})
                        elif row['kind'] == 'effort':
                            value=None if row['text']=='auto' else row['text']
                            if value is not None:
                                value = await self._validate_effort(value) or value
                            self.manual_effort=value
                            self.control.set_effort(value)
                            self.metrics.request_effort(value if value != self.metrics.state.effort else None,
                                                        '用户在 HUD 手动切换推理强度')
                            self.control.mark(row['id'],'submitted','已恢复自动调整' if value is None else f'已固定为 {value}，下一轮生效')
                            if self.turn_active and self.turn_id and not self.turn_done.is_set():
                                note=(f'用户已手动固定推理强度为 {value}。当前工具或动作完成后，请简短结束本轮，系统将按新档位自动继续。不要因此暂停或结束试玩。'
                                      if value else '用户已恢复自动推理强度，你可以按需调整；之前的手动固定要求已撤回。')
                                self.pending_messages.append({**row,'text':notification('effort', facts=note, cfg=self.cfg)})
                        elif row["kind"] == "pause":
                            self.paused = True
                            self.pausing = True
                            self.control.heartbeat(paused=False, phase="pausing", session_id=self.session_id)
                            interrupt_error = None
                            try:
                                await self._interrupt_user()
                            except Exception as exc:
                                interrupt_error = exc
                            # An RPC failure does not mean the current game call
                            # returned. Keep the transition guard until its boundary.
                            async with self.action_lock:
                                if self.pause_at is None:
                                    self.pause_at = time.monotonic()
                                    self.metrics.pause()
                                self.metrics.update(status="net_wait" if getattr(self, 'model_waiting', False) else "paused")
                            try:
                                fault = json.loads(row['text']).get('pause_fault') if row['text'] else None
                            except (ValueError, AttributeError):
                                fault = None
                            if isinstance(fault, dict) and isinstance(fault.get('reason'), str):
                                self._failure_callback(fault['reason'], category=fault.get('category'))
                            if interrupt_error is not None:
                                log_exception('[control] 游戏已暂停，但模型中断失败', interrupt_error)
                                self._failure_callback(str(interrupt_error), category='model_interrupt', error=interrupt_error)
                                raise RuntimeError('游戏操作已归还并保持暂停，但模型中断未确认：' + str(interrupt_error)) from interrupt_error
                            self.control.mark(row["id"], "submitted", "当前动作已结束，试玩已暂停")
                        elif row["kind"] == "resume":
                            if self.token_drift is not None and self.token_drift.unknown:
                                raise ValueError('Token 推进执行范围未确认，请先人工核验 token_drift.json；保持暂停，不自动重放。')
                            if getattr(self, '_bridge_reload_failed', False):
                                raise ValueError('桥接重载尚未接回，请先重试重载；不能直接恢复游戏输入')
                            if self.chat_only:
                                raise ValueError("本次试玩已经完成。当前只能聊天，开始新试玩需要另行指定目标。")
                            map_fault = (getattr(self.session, '_map_task_scope_fault', None)
                                         or getattr(self.session, '_map_task_sync_fault', None))
                            if map_fault:
                                await asyncio.to_thread(self.session.recheck_map_task)
                                if reason := (getattr(self.session, '_map_task_sync_fault', None)
                                              or getattr(self.session, '_map_task_scope_fault', None)):
                                    raise ValueError(reason)
                            await self._resume_control(row)
                    except Exception as exc:
                        budget_action = row['kind'] == 'wall_budget'
                        if budget_action and control_database_busy(exc):
                            break   # Keep the request queued and retry on the next control tick.
                        try:
                            self.control.mark(row['id'], 'error', str(exc), timeout=0 if budget_action else 5)
                        except sqlite3.OperationalError as error:
                            if not budget_action or not control_database_busy(error):
                                raise
                            break
                    finally:
                        if row["kind"] == "pause":
                            self.pausing = False
                self._mark_delivered_notes()
                if self.turn_active and self.turn_id and not self.turn_done.is_set() and self._can_steer_controls():
                    await self._yield_for_fast_change()
                    for row in list(self.pending_messages):
                        if row.get("attempted_turn") == self.turn_id:
                            continue
                        if row.get("next_turn") and not self.capabilities.live_steering:
                            continue          # 系统通知（推演设置已生效）不打断这一轮，留到下一轮
                        row["attempted_turn"] = self.turn_id
                        # 提交期间先移出待启动队列，避免轮次结束时被重复带入下一轮。
                        self.pending_messages.remove(row)
                        try:
                            text = row["text"] + ('\n' + self._paused_notice() if self.paused and not self.chat_only else '')
                            if not self.capabilities.live_steering:
                                raise RuntimeError('执行器不支持向活动轮追加输入')
                            await self._steer_user(text)
                            self.control.mark(row["id"], "submitted", "已提交给当前 agent 会话")
                        except Exception:
                            self.pending_messages.append(row)
                            # 当前轮次刚结束或暂不能追加输入：下一轮带入，不丢消息。
                            self.control.mark(row["id"], "waiting", "等待下一轮提交")
                            await self._interrupt_user()
                self._publish_control_state()
                await asyncio.sleep(.1)
        finally:
            if map_append is not None:
                # The final summary must see every append accepted by this controller.
                cancelled = False
                while not map_append.done():
                    try:
                        await asyncio.shield(map_append)
                    except asyncio.CancelledError:
                        cancelled = True
                map_append.result()
                if cancelled:
                    raise asyncio.CancelledError

    def _owns_bridge_connection(self):
        client = getattr(self.session, 'client', None) if self.session is not None else None
        if client is None:
            return False
        sock = getattr(client, 'sock', None)
        return sock is None or sock.fileno() >= 0

    async def _reload_bridge(self, row):
        if not self._owns_bridge_connection():
            raise ValueError('当前主控已没有游戏连接，不能重载桥接；不自动另连或接管游戏')
        from .bridge_reload import reload_bridge, options
        request = options(json.loads(row['text'] or '{}'), fill_defaults=False)
        was_paused = self.paused
        started_pause = self.pause_at is None
        self.paused, self.pausing = True, True
        self.control.mark(row['id'], 'waiting', '等待当前动作完成，再撤销尚未提交的重载交接' if request.get('abort')
                          else '等待当前动作完成，再重载桥接并保持原录像')
        try:
            async with self.action_lock:
                if started_pause:
                    self.pause_at = time.monotonic()
                    self.metrics.pause()
                self.metrics.update(status='paused')
                cancel = threading.Event()
                worker = asyncio.create_task(asyncio.to_thread(reload_bridge, self.session, self.run_dir, request, cancel=cancel,
                                                              owner_was_paused=was_paused,
                                                              progress=lambda text: self.control.mark(row['id'], 'waiting', text)))
                try:
                    result = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    # to_thread cancellation does not stop the worker. Keep the
                    # action lock until it acknowledges cancellation, so cleanup
                    # cannot race an unfinished commit on the owner connection.
                    cancel.set()
                    while not worker.done():
                        try:
                            await asyncio.shield(worker)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                    self.paused = True
                    self.cfg._keep_frozen = True
                    worker_error = worker.exception() if not worker.cancelled() else None
                    completed = not worker.cancelled() and worker_error is None and worker.result().get('phase') in {'finished', 'aborted'}
                    self._bridge_reload_failed = getattr(worker_error, 'reload_held', not completed)
                    self.metrics.update(status='paused')
                    self.control.mark(row['id'], 'error', '重载已完成，但控制任务取消，试玩保持暂停' if completed
                                      else '重载等待已取消，原录像与交接保留，试玩保持暂停')
                    raise
                self._bridge_reload_failed = False
                self.paused = (self.session.done or getattr(self, '_model_catalog_fault', False)
                               or result.get('owner_was_paused', was_paused))
                if not self.paused:
                    self._release_play_time()
            if result.get('phase') == 'aborted':
                # Nothing was committed: the original bridge, room and observation stay valid.
                self.control.mark(row['id'], 'submitted', '已撤销尚未提交的重载交接，原桥接继续运行，游戏与录像未改变')
                return
            recording_note = ('原录像继续' if (result.get('before') or {}).get('recording', {}).get('active')
                              else '原录制状态保持不变')
            self.control.mark(row['id'], 'submitted', f'桥接 {result.get("version")} 已接回，{recording_note}')
            if not self.session.done and not self.external_transport:
                scene_note = ('游戏场景保持原对象与进度，未代按确认。' if result.get('scene_mode') == 'preserve' else
                              '当前房间经 Everest 正常重载，主控仍核验原存档与房间。')
                self.pending_messages.append({**row, 'id': 'bridge_reload:' + str(row['id']), 'next_turn': True,
                    'text': notification('bridge_reload', facts='桥接代码已重载并接回，' + recording_note + '。' + scene_note +
                            '请先重新 observe 核对状态，不沿用旧实体编号，不重复已经执行的动作。', cfg=self.cfg)})
        except Exception as exc:
            self._bridge_reload_failed = getattr(exc, 'reload_held', False)
            self.paused = True
            self.cfg._keep_frozen = True
            self.metrics.update(status='paused')
            self._failure_callback(str(exc), category='bridge_reload', error=exc)
            raise
        finally:
            self.pausing = False

    def _bridge_reload_status(self):
        return {'bridge_reload_control': bool(self._owns_bridge_connection()
                                             and getattr(self.session, 'bridge_reload_supported', False)),
                'bridge_reload_failed': getattr(self, '_bridge_reload_failed', False)}

    def _playback_status(self):
        playback = getattr(self.session, 'playback', None)
        enabled = bool(getattr(playback, 'collect', False) and not self.chat_only
                       and not getattr(self, 'prepare_only', False) and not self.session.done
                       and not getattr(self, '_bridge_reload_failed', False))
        return {'playback_control': enabled, 'playback_enabled': bool(enabled and playback.enabled)}

    def _act_limit_status(self):
        enabled = (not self.chat_only and not getattr(self, 'prepare_only', False)
                   and self.session is not None and not self.session.done
                   and callable(getattr(self.session, 'update_act_limit', None)))
        return {'act_limit_control': bool(enabled),
                'act_limit_settings': self.session.act_limit_settings() if enabled else None}

    def _sim_status(self):
        from dataclasses import fields
        from .sim_assist import AssistRules
        from .tuning import TUNABLES
        enabled = (not self.chat_only and self.session is not None and not self.session.done
                   and bool(getattr(self.session, 'sim_energy', None))
                   and callable(getattr(self.session, 'update_simulation', None)))
        if not enabled:
            return {'sim_control': False}
        return {'sim_control': True, 'sim_settings': {
            'rules': {'assist_' + item.name: getattr(self.session.assist_rules, item.name) for item in fields(AssistRules)},
            'energy': self.session.sim_energy.snapshot(),
            'parameters': [{'key': item.key, 'label': item.label, 'min': item.low, 'max': item.high, 'unit': item.unit}
                           for item in TUNABLES if item.key.startswith('assist_')]}}

    def _fast_status(self):
        return {'fast_control':self.capabilities.fast, 'fast':self.fast_mode,
                'fast_current':self.turn_fast if self.turn_active else None,
                'fast_pending':bool(self.capabilities.fast and self.turn_active and self.turn_fast != self.fast_mode)}

    def _chapter_reset_status(self):
        from .action_policy import full_control, permissions_for
        permissions = permissions_for(self.cfg).snapshot()
        return {'chapter_reset_control': bool(self.session is not None and not self.session.done and not self.chat_only),
                'action_permissions': permissions,
                'action_policy_supported': getattr(self.session, 'action_policy_supported', None) == 1,
                'action_permissions_fixed': full_control(self.cfg),
                'allow_chapter_reset': all(permissions.values()),
                'chapter_reset_guard_supported': bool(getattr(self.session, 'chapter_reset_guard_supported', False))}

    def _detour_status(self):
        """计划外地图开关仅用于章节计划，试玩期间可调整。"""
        session = self.session
        enabled = (session is not None and not session.done and not self.chat_only
                   and getattr(self.cfg, 'play_scope', 'chapter') not in {'visited', 'map_task'}
                   and getattr(session, 'action_policy_supported', None) == 1)
        return {'detour_control': bool(enabled), 'allow_detour': bool(getattr(self.cfg, 'allow_detour', False)),
                'detour_supported': bool(getattr(session, 'map_entry_set_supported', False))}

    async def _yield_for_fast_change(self):
        if not self.capabilities.fast or not self.capabilities.live_steering or self.turn_fast == self.fast_mode:
            return
        key=(self.turn_id,self.fast_mode)
        if key == self._fast_yield_requested:
            return
        try:
            await self._steer_user(notification('fast', facts=f'用户更新了 Fast 设置：{"开启" if self.fast_mode else "关闭"}，下一轮生效。当前试玩设置：{"暂停" if self.paused else "运行"}。', cfg=self.cfg))
        except Exception:
            return  # a turn/start or turn/completed race; recheck state on the next control tick
        self._fast_yield_requested=key

    def _can_steer_controls(self):
        return True

    def _effort_status(self):
        return {'effort_control':not self.external_transport, 'interrupt_control': bool(getattr(self, 'supports_interrupt', False)),'effort':self.metrics.state.effort,
                'park_control': self._can_park(),
                'effort_pending':self.metrics.state.effort_pending,'effort_manual':self.manual_effort,
                'effort_levels':getattr(self, 'runtime_efforts', self.capabilities.effort_levels),
                'model_catalog_error':getattr(self.metrics.state, 'model_catalog_error', '')}

    def _can_park(self):
        # 挂起以切换：两个执行器相同（原生保存退出到菜单、交还游戏，之后接回原会话续跑）
        return (not self.chat_only and self.session is not None
                and not self.session.done and self.paused and not self.pausing and not self.turn_active
                and not self.stop_requested and not getattr(self, '_bridge_reload_failed', False)
                and type(getattr(self.cfg, 'save_slot', None)) is int)

    def _cutscene_status(self):
        return {'cutscene_control':getattr(self.session, 'cutscene_tool', True) and not getattr(self.session, 'map_task', None),
                'cutscene_mode':self.control.cutscene_preference() or self.cfg.cutscene_mode}

    def _chapter_status(self):
        if self.session is None or not hasattr(self.session, "chapter_plan") or self.chat_only:
            return {"chapters_control": False, "map_task_append_control": False}
        plan = self.session.chapter_plan()
        task = plan.get('map_task')
        return {"chapters_control": not (self.session.done or self.external_transport or task),
                "map_task_append_control": bool(task and not (self.session.done or self.stop_requested or self.goal_finishing
                                                               or task['completed'] or task['index'] >= task['total']
                                                               or task['total'] >= 100)),
                "chapter_plan": plan}

    def _goal_status(self):
        if self.session is None or not hasattr(self.session, "goals"):
            return {"goals_enabled": False, "goal": None}
        return {"goals_enabled": not self.session.done and not self.goal_finishing,
                "goal": self.session.goals.snapshot()}

    async def _check_goal(self):
        if self.session is None or not hasattr(self.session, "goals") or self.goal_finishing:
            return
        if self.session.goals.check(self.session.goal_values()):
            self.goal_finishing = True
            self.paused = True
            await self._interrupt_user()
            async with self.action_lock:
                await asyncio.to_thread(self.session.finish_user_stop)
