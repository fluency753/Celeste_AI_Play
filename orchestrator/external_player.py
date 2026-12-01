"""Run the controller lifecycle for a desktop chat that owns its own model turns."""
from __future__ import annotations

import asyncio
import time

from .run_log import log_exception
from .session_controls import SessionControls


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
        if getattr(cfg, 'external_player_wake', False):
            from .desktop_wake import DesktopWake
            self.desktop = DesktopWake(cfg.external_player, cfg.workspace_dir, run_dir)
        self._init_controls(start_paused=start_paused or self.desktop is not None)
        self.action_lock = session.tool_lock
        session.external_tool_guard = self._tool_guard
        session.wall_budget_expired = self._deadline_reached

    def _remaining(self):
        return self.cfg.budget_seconds - self.metrics.elapsed()

    def _deadline_reached(self):
        if not self.budget_reached and self._remaining() <= 0:
            self.budget_reached = True
        return self.budget_reached

    def _tool_guard(self, name, arguments=None):
        if not self.ready:
            return '主控正在接回游戏与录像，请等工具服务就绪后重试。'
        if self._deadline_reached():
            return '现实时间预算已用完，本次游戏工具未执行。'
        return super()._tool_guard(name, arguments)

    async def _interrupt_user(self):
        # The desktop owns its turn. SessionControls still closes the game gate and waits for its tool lock.
        if self.wake_task is not None:
            self.wake_cancelled = True
            self.wake_task.cancel()

    async def _resume_control(self, row):
        if self.desktop is None or not self.paused:
            await super()._resume_control(row)
            return
        if self.wake_task is not None:
            raise ValueError('正在等待原桌面会话启动，请勿重复继续')
        self.control.mark(row['id'], 'waiting', '等待原桌面会话启动，预算保持暂停')
        self.wake_action = row['id']
        self.wake_cancelled = False
        self.wake_observed = False
        self.wake_task = asyncio.create_task(self.desktop.start())

    async def _sync_desktop(self):
        if self.wake_task is None and self.paused:
            return
        try:
            active = await self.desktop.active_turn()
        except (RuntimeError, OSError) as exc:
            active = False
            log_exception('[run] 无法读取桌面轮次状态', exc, stack=False)
        if (active and self.wake_task is not None and not self.wake_observed and not self.wake_cancelled
                and not self.stop_requested and not self.pausing):
            self._resume_play()
            self.wake_observed = True
            self.control.mark(self.wake_action, 'submitted', '已确认原桌面会话开始，恢复计时')
        if self.wake_task is not None and self.wake_task.done():
            task, self.wake_task = self.wake_task, None
            try:
                task.result()
                if not self.wake_observed:
                    raise ValueError('桌面会话当前没有运行的轮次，预算保持暂停')
            except asyncio.CancelledError:
                if not self.wake_observed:
                    self.control.mark(self.wake_action, 'error', '已取消唤起，预算保持暂停')
            except TimeoutError:
                if not self.wake_observed:
                    self.control.mark(self.wake_action, 'error', '未在时限内确认桌面会话开始，预算保持暂停')
            except Exception as exc:
                if self.wake_observed:
                    log_exception('[run] 桌面唤起后清理队列失败', exc)
                else:
                    self.control.mark(self.wake_action, 'error', str(exc))
        if not self.paused and not active:
            self.paused = True
            self.pause_at = time.monotonic()
            self.metrics.pause()
            self.metrics.update(status='paused')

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
        self.metrics.track_wall_budget(self._remaining)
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
                if self.desktop is not None:
                    await self._sync_desktop()
                if not self.paused and (gone := self.session.game_exit_notice()):
                    self._agent_pause(gone, kind='error', category='external_dependency')
                await asyncio.sleep(.1)
        except Exception:
            if not self.session.done:
                self.retain_for_resume = True
            raise
        finally:
            self.stop_requested = True
            tasks = (self.control_task, self.heartbeat_task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.wake_task is not None:
                self.wake_task.cancel()
                await asyncio.gather(self.wake_task, return_exceptions=True)
            async with self.action_lock:
                await asyncio.to_thread(self._wait_for_bridge_boundary)
            self.metrics.pause()
            self.metrics.finish_wall_budget()
            self.control.heartbeat(stopped=True, phase='stopped')
