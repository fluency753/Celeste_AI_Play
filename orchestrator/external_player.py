"""Run the controller lifecycle for a desktop chat that owns its own model turns."""
from __future__ import annotations

import asyncio
from collections import deque
import json
import threading
import time

from .run_log import log_exception
from .play_lifecycle import MAX_IDLE_TURNS
from .session_controls import SessionControls
from .telemetry import publish


class ExternalPlayer(SessionControls):
    external_transport = True
    supports_interrupt = True
    chat_only = False
    session_id = None  # No controller-owned transcript. The desktop ID is in run_state.external_player.
    turns = 0

    def __init__(self, cfg, run_dir, session, metrics, *, start_paused=False):
        self.cfg, self.run_dir, self.session, self.metrics = cfg, run_dir, session, metrics
        self.retain_for_resume = False
        self.ready = False
        self.budget_reached = False
        self.desktop = self.wake_task = None
        self.desktop_turn = None
        self.history_turn = None
        self.history_lock = threading.Lock()
        self.history_pending = deque()
        self.history_retry_at = 0
        self.idle_turns = 0
        self.public_ids = set()
        if getattr(cfg, 'external_player_wake', False):
            from .desktop_wake import DesktopWake
            self.desktop = DesktopWake(cfg.external_player, cfg.workspace_dir, run_dir)
        self._init_controls(start_paused=start_paused or self.desktop is not None)
        self.action_lock = session.tool_lock
        session.external_tool_guard = self._tool_guard
        session.wall_budget_expired = self._deadline_reached

    def _deadline_reached(self):
        with self._wall_budget_lock:
            if not self.budget_reached and self._play_budget_remaining() <= 0:
                self.budget_reached = True
            return self.budget_reached

    def _tool_guard(self, name, arguments=None):
        if not self.ready:
            return '主控正在接回游戏与录像，请等工具服务就绪后重试。'
        if self._deadline_reached():
            return '现实时间预算已用完，本次游戏工具未执行。'
        if self.desktop is not None and self.pause_at is not None and (self.wake_task is not None or not self.paused):
            return '主控正在等待已绑定的桌面会话开始，本次游戏工具未执行。'
        return super()._tool_guard(name, arguments)

    async def _interrupt_user(self):
        # The desktop owns its turn. SessionControls still closes the game gate and waits for its tool lock.
        self._cancel_wake(self.wake_task)
        self._close_history_turn()

    def _record_history_boundary(self, turn, phase, wall):
        self.history_pending.append({'thread': self.cfg.external_player, 'turn': turn,
                                     'phase': phase, 'wall': wall})
        self._flush_history_boundaries()

    def _flush_history_boundaries(self, *, force=False):
        if not self.history_pending or (not force and time.monotonic() < self.history_retry_at):
            return
        try:
            with (self.run_dir / 'desktop_turns.jsonl').open('a', encoding='utf-8') as stream:
                while self.history_pending:
                    stream.write(json.dumps(self.history_pending[0]) + '\n')
                    stream.flush()
                    self.history_pending.popleft()
        except OSError as error:
            self.history_retry_at = time.monotonic() + 1
            log_exception('[run] 无法记录接管轮次的工具历史范围', error, stack=False)

    def _close_history_turn(self):
        with self.history_lock:
            if self.history_turn is not None:
                self._record_history_boundary(self.history_turn, 'stop', time.time())
                self.history_turn = None

    def _cancel_wake(self, task):
        if task is not None and task is self.wake_task and not self.wake_cancelled:
            self.wake_cancelled = True
            task.cancel()

    def _agent_pause(self, *args, **kwargs):
        paused = super()._agent_pause(*args, **kwargs)
        if paused:
            self._close_history_turn()
            if (task := self.wake_task) is not None:
                task.get_loop().call_soon_threadsafe(self._cancel_wake, task)
        return paused

    async def _resume_control(self, row):
        if self.wake_task is not None:
            raise ValueError('正在等待原桌面会话启动，请勿重复继续')
        if self.desktop is None or not self.paused:
            await super()._resume_control(row)
            return
        self.control.mark(row['id'], 'waiting', '等待原桌面会话启动，预算保持暂停')
        self.idle_turns = 0
        self._wake(row['id'], attach_only=row.get('text') == 'attach-active')

    def _wake(self, action=None, *, attach_only=False):
        self.wake_requested_wall = time.time()
        self.wake_action = action
        self.wake_attach_only = attach_only
        self.wake_cancelled = False
        self.wake_observed = False
        self.desktop.confirmed_turn = None
        def permitted():
            return (not self.wake_cancelled and self._play_can_continue()
                    and (action is not None or not self.paused))

        text = '继续' if action is not None else self._continue_turn_prompt()
        self.wake_task = asyncio.create_task(self.desktop.start(text, attach=action is not None,
                                                               attach_only=attach_only, permitted=permitted))

    def _play_can_continue(self):
        return not self._deadline_reached() and self._play_can_start_turn()

    def _wake_failed(self, reason):
        if self.wake_observed:
            return
        if self.wake_action is not None:
            self.control.mark(self.wake_action, 'error', reason)
            self.wake_action = None
        elif not self.paused and self._play_can_continue():
            self._agent_pause(reason, kind='error', category='external_dependency')

    async def _sync_desktop(self):
        with self.history_lock:
            self._flush_history_boundaries()
        if self.wake_task is None and self.desktop_turn is None:
            return
        if (self.wake_task is not None and not self.wake_observed and not self.wake_cancelled
                and (confirmed := self.desktop.confirmed_turn) and self._play_can_continue()
                and (self.wake_action is not None or not self.paused)):
            if self.desktop_turn != confirmed:
                self.public_ids.clear()
            self.desktop_turn = confirmed
            self.wake_observed = True
            self._close_history_turn()
            with self.history_lock:
                self._record_history_boundary(confirmed, 'start', self.wake_requested_wall)
                self.history_turn = confirmed
        try:
            active, terminal, messages, used_tools = (await self.desktop.status(self.desktop_turn)
                if self.desktop_turn is not None else (None, None, [], False))
        except (RuntimeError, OSError) as exc:
            log_exception('[run] 无法读取桌面轮次状态', exc, stack=False)
            self._close_history_turn()
            if self.wake_task is not None and self.wake_action is not None:
                self.control.mark(self.wake_action, 'error', str(exc))
                self.wake_action = None
            if self.wake_task is not None:
                await self._interrupt_user()
            self.metrics.set_compacting(False)
            if not self.paused:
                self._agent_pause('无法核对桌面会话轮次，试玩已暂停。', kind='error',
                                  category='external_dependency', error=exc)
            self.desktop_turn = None
            return
        if (self.wake_task is not None and self.wake_observed and self.pause_at is not None
                and active == self.desktop_turn and self._play_can_continue() and not self.wake_cancelled
                and (not self.paused or self.wake_action is not None)):
            self._resume_play()
            if self.wake_action is not None:
                self.control.mark(self.wake_action, 'submitted', '已确认原桌面会话开始，恢复计时')
                self.wake_action = None
        for kind, ident, text, wall in messages:
            key = kind, ident
            if key in self.public_ids:
                continue
            if kind == 'message':
                self._public_message(ident, text, wall=wall)
            else:
                self._public_compaction(ident, completed=kind == 'compaction_completed', wall=wall)
            self.public_ids.add(key)
        if self.desktop_turn is not None and active != self.desktop_turn:
            self.metrics.set_compacting(False)
        if self.wake_task is not None and self.wake_task.done():
            if (not self.wake_observed and not self.wake_cancelled and self.desktop.confirmed_turn
                    and self._play_can_continue() and (self.wake_action is not None or not self.paused)):
                return  # Confirmation arrived during the log read. Process that turn on the next poll.
            task, self.wake_task = self.wake_task, None
            try:
                task.result()
                if not self.wake_observed:
                    self._wake_failed('桌面会话启动未确认，预算保持暂停')
            except asyncio.CancelledError:
                self._wake_failed('已取消唤起，预算保持暂停')
            except TimeoutError:
                self._wake_failed('未在时限内确认桌面会话开始，预算保持暂停')
            except Exception as exc:
                if self.wake_observed:
                    log_exception('[run] 桌面唤起后清理队列失败', exc)
                else:
                    self._wake_failed(str(exc))
        if self.desktop_turn is None or active == self.desktop_turn or not self._play_can_continue():
            return
        self._hold_play_time('thinking')
        if self.wake_task is not None:
            return
        completed = terminal == 'task_complete' and active is False
        if self.paused:
            if not self.wake_observed or self.wake_cancelled or self.wake_action is None:
                return
            if not completed or self.wake_attach_only:
                self.control.mark(self.wake_action, 'error', '桌面试玩轮次在恢复前中断，试玩保持暂停')
                self.wake_action = self.desktop_turn = None
                self._close_history_turn()
                return
            self.control.mark(self.wake_action, 'submitted', '已确认原桌面会话运行并结束本轮')
            self.wake_action = None
            self._resume_play()
            self._hold_play_time('thinking')
        turn, self.desktop_turn = self.desktop_turn, None
        self._close_history_turn()
        if completed:
            self.idle_turns = 0 if used_tools else self.idle_turns + 1
            if self.idle_turns >= MAX_IDLE_TURNS:
                reason = f'桌面 Player 连续 {MAX_IDLE_TURNS} 轮没有调用工具，试玩已暂停。'
                self._agent_pause(reason, kind=None)
                try:
                    publish(self.run_dir, f'system:idle-turns:{turn}', reason, role='system', kind='系统')
                except OSError as error:
                    log_exception('[run] ' + reason + '无法写入 HUD', error, stack=False)
                return
            self._wake()
        else:
            self._agent_pause('桌面试玩轮次中断或被替换，试玩已暂停。', kind='error', category='external_dependency')

    def _can_park(self):
        return False

    def _wait_for_bridge_boundary(self):
        # An HTTP request can be cancelled while its synchronous bridge worker is still running.
        with self.session.lock:
            pass

    async def run(self, web_task):
        if self.paused:
            self.pause_at = time.monotonic()
            self.metrics.pause(since=self.metrics._t0 if self.desktop is not None else None)
            self.metrics.update(status='paused')
        self.metrics.track_wall_budget(self._play_budget_remaining)
        self.control_task = asyncio.create_task(self._controls())
        self.heartbeat_task = asyncio.create_task(self._heartbeat())
        self.ready = True
        try:
            while True:
                if self.control_task.done():
                    await self.control_task
                if self.heartbeat_task.done():
                    await self.heartbeat_task
                if web_task.done():
                    if not web_task.cancelled():
                        await web_task
                    raise RuntimeError('桌面 Player 的游戏工具服务提前退出')
                if self.session.done or self.stop_requested or self._deadline_reached():
                    self.metrics.pause()
                    self._close_history_turn()
                    if self.interrupted_for_resume:
                        await self.interrupt_ready.wait()
                    # No cleanup can overtake a tool's bridge or recording acknowledgement.
                    async with self.action_lock:
                        await asyncio.to_thread(self._wait_for_bridge_boundary)
                        if self.session.done:
                            return self.session.done_reason
                        if self.stop_requested:
                            return self.stop_reason
                        self.retain_for_resume = True
                        return '现实时间预算用完'
                if not self.paused and (gone := self.session.game_exit_notice()):
                    self._agent_pause(gone, kind='error', category='external_dependency')
                if self.desktop is not None:
                    await self._sync_desktop()
                await asyncio.sleep(.1)
        except Exception:
            if not self.session.done:
                self.retain_for_resume = True
            raise
        finally:
            self.stop_requested = True
            self._close_history_turn()
            tasks = (self.control_task, self.heartbeat_task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.wake_task is not None:
                self._cancel_wake(self.wake_task)
                await asyncio.gather(self.wake_task, return_exceptions=True)
            async with self.action_lock:
                await asyncio.to_thread(self._wait_for_bridge_boundary)
            self.metrics.set_compacting(False)
            self.metrics.pause()
            self.metrics.finish_wall_budget()
            with self.history_lock:
                self._flush_history_boundaries(force=True)
            self.control.heartbeat(stopped=True, phase='stopped')
