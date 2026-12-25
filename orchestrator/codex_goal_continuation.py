"""Adopt Goal-driven turns from the Player's own App Server."""
import asyncio
from collections import deque
import sys
import time

from .codex_recovery import is_usage_limit, requires_login
from .codex_rpc import CodexRPCError
from .play_lifecycle import MAX_IDLE_TURNS


OBJECTIVE = (
    '【Celeste AI Play 主控续轮】继续完成主控已交代的当前试玩目标。'
    '按最新目标、游戏观察和工具回执推进。章节、速通成绩、有效 single run、录制和目标达成以主控核验为准。'
    '需要核对实时目标与计时时，查看 celeste_observe 的 time 观测。'
    '主控管理原生 Goal 的状态。如果需要人的帮助，用现有阻塞工具报告。每轮延续已验证的进展。'
)


class GoalActivationSkipped(RuntimeError):
    """The controller revoked permission before sending the activation."""


class CodexGoalContinuation:
    def __init__(self, runner):
        self.runner = runner
        self.running = self.armed = False
        self.status = None
        self.notice_serial = 0
        self.prepared = self.foreign = False
        self.admitted = False
        self.activation_sent = False
        self.terminal_error = None
        self.map_wait = None
        self.last_activity = 0.
        self.idle_turns = 0
        self.tool_count = 0
        self.recent_turns = deque(maxlen=64)
        self.terminal_turns = deque(maxlen=64)
        self.budget_terminal = None
        self.lock = asyncio.Lock()

    def hold(self, reason):
        r = self.runner
        r._agent_pause(reason, kind='error', category='native_goal')
        from .telemetry import publish
        try:
            publish(r.run_dir, f'system:native-goal:{r.turns}', reason, role='system', kind='系统')
        except OSError as error:
            print(f'[codex] {reason} HUD 记录未写入：{error}', flush=True)

    async def read_before_resume(self, thread_id):
        """A stored active Goal can start sampling during thread/resume."""
        rpc = self.runner.rpc
        goal = (await rpc.request('thread/goal/get', {'threadId': thread_id}, timeout=5))['goal']
        if goal is None:
            return
        if goal.get('objective') != OBJECTIVE:
            raise RuntimeError('原会话已有其他原生 Goal。请从其原控制端处理，再启用试玩原生续轮。')
        self.status = goal['status']
        if self.status == 'active':
            raise RuntimeError('原会话仍有活动的原生 Goal。请在其控制端先暂停 Goal，'
                               '或用 --no-native-continuation 接回同一个试玩会话。')

    async def prepare(self):
        await self._set('paused', include_objective=True)
        self.prepared = True

    async def _set(self, status, *, include_objective=False):
        serial = self.notice_serial
        params = {'threadId': self.runner.session_id, 'status': status}
        if status == 'active' or include_objective:
            params['objective'] = OBJECTIVE
        async with asyncio.timeout(2 if status == 'paused' else 5):
            goal = (await self.runner.rpc.request('thread/goal/set', params, timeout=5))['goal']
        if goal.get('objective') != OBJECTIVE or goal.get('status') != status:
            raise RuntimeError('Codex 没有确认主控请求的原生 Goal 状态。')
        if serial == self.notice_serial and (self.armed or status != 'active'):
            self.status = status

    async def pause(self):
        try:
            await self._pause_goal()
        except Exception as error:
            self._close_unconfirmed_goal(error)
            raise

    async def _pause_goal(self):
        async with self.lock:
            self.armed = False
            if self.activation_sent and self.status == 'active' and not self.foreign:
                try:
                    await self._set('paused')
                except Exception:
                    self.activation_sent = False
                    raise
            self.activation_sent = False

    def _close_unconfirmed_goal(self, error):
        r = self.runner
        r._run_exiting = True
        r._hold_model_failure()
        if not r.rpc.closing:
            try:
                r.rpc.begin_close()
            except OSError as close_error:
                error.add_note(f'关闭 App Server 输入失败：{close_error}')

    def permitted(self):
        r = self.runner
        return not (r.paused or r.model_waiting or r._run_exiting) and r._play_can_start_turn() and not r.wall_budget_expired()

    def allows_turn_tools(self):
        return not self.foreign and (not self.running or self.admitted and self.permitted()
                                     and not self.immediate_handoff())

    def before_activate(self):
        if not self.armed or not self.permitted() or self.needs_controller_turn():
            raise GoalActivationSkipped()
        self.activation_sent = True

    async def activate(self):
        self.armed = True
        self.status = 'active'
        task = asyncio.create_task(self._set('active'))
        try:
            while not task.done() and self.armed and self.permitted() and not self.needs_controller_turn():
                await asyncio.wait({task}, timeout=.05)
            if task.done():
                try:
                    task.result()
                except GoalActivationSkipped:
                    self.armed = False
            elif not self.activation_sent:
                self.armed = False
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def notice(self, method, params):
        if not self.prepared and not self.running:
            return
        if method not in {'thread/goal/updated', 'thread/goal/cleared'}:
            return
        goal = params.get('goal') or {}
        if goal.get('objective') == OBJECTIVE:
            self.status = goal.get('status')
            self.notice_serial += 1
            return
        self.foreign = True
        r = self.runner
        r._hold_model_failure()
        r.fatal = '试玩线程的原生 Goal 已被清除或替换，试玩已停止。'
        r.turn_done.set()

    def started(self, turn_id):
        r = self.runner
        if not self.running or turn_id in self.recent_turns:
            return
        if r.turn_active:
            raise RuntimeError('Codex 原生续轮在上一轮结束前交付了新的轮次。')
        self.last_activity = time.monotonic()
        self.recent_turns.append(turn_id)
        self.admitted = self.armed and self.permitted() and not self.needs_controller_turn()
        self.tool_count = r.metrics.state.tool_calls or 0
        r._begin_codex_turn(r.metrics.state.effort, r.turn_fast)
        r.turn_id = turn_id
        r.metrics.turn_acknowledged(turn_id)

    def completed(self):
        r = self.runner
        status = r.turn_result.get('status')
        if status in {'completed', 'interrupted', 'failed'}:
            turn_id = r.turn_result['id']
            self.terminal_turns.append(turn_id)
            if self.budget_terminal and turn_id == self.budget_terminal[0]:
                self.budget_terminal[1].set()
        admitted, self.admitted = self.admitted, False
        r._end_model_turn()
        r.turn_active, r.turn_id = False, None
        self.last_activity = time.monotonic()
        if status == 'completed' and admitted:
            r._model_recovered()
            self.map_wait = r._map_wait_requests()
            used_tools = (r.metrics.state.tool_calls or 0) > self.tool_count
            self.idle_turns = 0 if used_tools or self.map_wait is not None else self.idle_turns + 1
            if self.idle_turns >= MAX_IDLE_TURNS and self.permitted():
                self.hold(f'Codex 原生续轮连续 {MAX_IDLE_TURNS} 轮没有调用工具，试玩已暂停。')
        elif status not in {'completed', 'interrupted'} or (
                status == 'interrupted' and admitted and not r.user_interrupted and self.permitted()):
            error = CodexRPCError(r.turn_result.get('error') or r.turn_result, context='Codex 原生轮次未完成')
            if is_usage_limit(error) or requires_login(error):
                r._run_exiting = True
                self.terminal_error = error
            elif self.terminal_error is None:
                self.terminal_error = error
        r.user_interrupted = False

    def needs_controller_turn(self):
        r = self.runner
        return (self.running and (self.map_wait is not None or self.terminal_error is not None)
                or self.immediate_handoff() or bool(r.pending_messages or r._fresh_notes()))

    def immediate_handoff(self):
        r = self.runner
        return bool(r.resume_notice or r.metrics.state.effort_pending or r.turn_fast != r.fast_mode
                    or any(not row.get('next_turn') for row in r.pending_messages))

    async def wait_idle(self, *, interrupt=True):
        r = self.runner
        # A continuation already admitted when the pause arrived can still
        # publish turn/started while the controller is waiting to take over.
        async with asyncio.timeout(5):
            while True:
                snapshot = await r.rpc.request('thread/read', {'threadId':r.session_id}, timeout=5)
                if not r.turn_active and snapshot['thread']['status']['type'] == 'idle':
                    return
                if interrupt and r.turn_active and (not self.allows_turn_tools() or not self.admitted):
                    await r._interrupt_user()
                await asyncio.sleep(.05)

    async def interrupt_at_deadline(self):
        r = self.runner
        turn_id = r.turn_id
        if not turn_id:
            return
        # An immediately following native turn resets the runner's ordinary
        # turn_done and turn_result. Keep the budget acknowledgement per turn.
        confirmed = asyncio.Event()
        self.budget_terminal = (turn_id, confirmed)
        request = asyncio.create_task(r.rpc.request(
            'turn/interrupt', {'threadId':r.session_id, 'turnId':turn_id}, timeout=5))
        try:
            await asyncio.wait_for(confirmed.wait(), timeout=5)
        except asyncio.TimeoutError as error:
            raise TimeoutError('预算已用完，Codex 原生轮次未确认结束。') from error
        finally:
            self.budget_terminal = None
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)

    async def expire(self):
        r = self.runner
        r._stop_budget_clock()
        # A slow or rejected Goal mutation must not postpone interrupting an
        # already acknowledged turn. The closed budget also denies any late tools.
        async def pause_and_confirm_idle():
            # expire owns transport shutdown until the interrupt receipt is drained.
            await self._pause_goal()
            await self.wait_idle(interrupt=False)

        goal_pause = asyncio.create_task(pause_and_confirm_idle())
        try:
            async with asyncio.timeout(6):
                while not goal_pause.done() or r.turn_active:
                    if r.turn_active and r.turn_id:
                        await self.interrupt_at_deadline()
                    else:
                        await asyncio.wait({goal_pause}, timeout=.05)
                goal_pause.result()
        except Exception as error:
            # A rejected stop cannot establish that another native turn will
            # not start. Close the dedicated transport before other cleanup.
            self._close_unconfirmed_goal(error)
            raise
        finally:
            goal_pause.cancel()
            await asyncio.gather(goal_pause, return_exceptions=True)

    async def watch_budget(self):
        while not self.runner.wall_budget_expired():
            await asyncio.sleep(.05)

    async def run(self):
        r = self.runner
        self.running = True
        self.terminal_error = None
        self.map_wait = None
        self.idle_turns = 0
        self.last_activity = time.monotonic()
        lifecycle = asyncio.create_task(self.drive())
        deadline = asyncio.create_task(self.watch_budget())
        budget_shutdown = False
        try:
            await asyncio.wait({lifecycle, deadline}, return_when=asyncio.FIRST_COMPLETED)
            if r.wall_budget_expired():
                # Stop waiting for a normal turn handoff (or its game action lock).
                # The game tool is owned separately and keeps its execution record.
                lifecycle.cancel()
                await asyncio.gather(lifecycle, return_exceptions=True)
                budget_shutdown = True
                await self.expire()
            else:
                lifecycle.result()
        finally:
            primary = sys.exception()
            for task in (lifecycle, deadline):
                task.cancel()
            await asyncio.gather(lifecycle, deadline, return_exceptions=True)
            try:
                if not budget_shutdown and not r.rpc.reader.done():
                    await self.pause()
            except Exception as error:
                if primary is None:
                    raise
                primary.add_note(f'暂停原生 Goal 失败：{error}')
            finally:
                self.running = False
        # A catalog pause or control handoff may have drained a failed final turn.
        if self.terminal_error and (is_usage_limit(self.terminal_error) or requires_login(self.terminal_error)
                                    or (not budget_shutdown and self.permitted())):
            raise self.terminal_error
        if not budget_shutdown and self.map_wait is not None:
            if (await r._wait_for_map_decision(lambda: not r.rpc.reader.done(), asked=self.map_wait)
                    and r.rpc.reader.done()):
                raise ConnectionError(r._rpc_disconnect_message('等待批准地图申请期间 Codex app-server 已断开'))

    async def drive(self):
        r = self.runner
        if not self.permitted():
            return
        await self.activate()
        while True:
            if r.rpc.reader.done():
                raise ConnectionError(r._rpc_disconnect_message('Codex 原生续轮连接已断开'))
            if r.fatal:
                raise RuntimeError(r.fatal)
            if not self.permitted():
                if r.wall_budget_expired():
                    return  # run() owns the deadline independently of this lifecycle.
                await self.pause()
                if r.turn_active and r.turn_id:
                    grace = r._goal_report_grace() if r.session.done else None
                    if grace is None and r.paused and not r.pausing and not r.stop_requested:
                        # Leave time for an accepted tool report to reach the originating turn.
                        grace = max(0, 5 - (time.monotonic() - r.pause_at)) if r.pause_at else 0
                    if grace:
                        await asyncio.sleep(min(grace, .05))
                        continue
                    await r._interrupt_user()
                await self.wait_idle()
                return
            if self.terminal_error:
                await self.pause()
                await self.wait_idle()
                raise self.terminal_error
            if self.status != 'active' and self.armed:
                self.hold('Codex 原生 Goal 已停止，主控尚未核验目标达成。')
                continue
            if r.turn_active and not self.admitted:
                await self.pause()
                await self.wait_idle()
                return
            if self.needs_controller_turn():
                await self.pause()
                if r.turn_active and self.immediate_handoff():
                    async with r.action_lock:
                        pass
                    await r._interrupt_user()
                    await self.wait_idle()
                    return
                if not r.turn_active:
                    await self.wait_idle()
                    return
            elif not self.armed and not r.turn_active:
                await self.wait_idle()
                return
            if not r.turn_active and time.monotonic() - self.last_activity > 10:
                self.hold('未收到 Codex 原生续轮启动回执，试玩已暂停。')
                continue
            await asyncio.sleep(.05)
