"""Game-side lifecycle decisions shared by model session transports."""
from __future__ import annotations

import asyncio
import time


MAX_IDLE_TURNS = 3
# 一轮里只用过这些工具：看状态、说话、申请地图，没有做别的事
WAITING_TOOLS = frozenset({'observe', 'narrate', 'request_map_entry'})


class PlayLifecycle:
    _map_waiting = False

    def _play_budget_remaining(self):
        return self.cfg.budget_seconds - self.metrics.elapsed()

    def _play_stop_requested(self):
        return self.stop_requested or self.goal_finishing or bool(self.session and self.session.done)

    def _play_can_start_turn(self):
        if self._play_stop_requested() or self.pausing or self._play_budget_remaining() <= 0:
            return False
        if self.session is None:
            return True
        goals = getattr(self.session, 'goals', None)
        return not (goals and goals.stop_motion.is_set() or self.session.game_exit_notice())

    def _hold_play_time(self, status):
        if self.pause_at is None:
            self.pause_at = time.monotonic()
            self.metrics.pause(status=status)

    def _release_play_time(self):
        if self._map_waiting:
            self.metrics.update(status='map_wait')
            return
        if self.pause_at is not None:
            self.paused_seconds += time.monotonic() - self.pause_at
            self.pause_at = None
            self.metrics.resume(quota=False)

    def _begin_tool_count(self):
        self._tools_before_turn, self._waiting_tools = self.metrics.state.tool_calls or 0, 0

    def _count_waiting_tool(self, name):
        if str(name or '').removeprefix('mcp__celeste__').removeprefix('celeste_') in WAITING_TOOLS:
            self._waiting_tools += 1

    def _open_map_requests(self):
        """当前目标下用户还没决定的范围外地图申请：编号 → 地图名。"""
        task = getattr(self.session, 'map_task', None)
        return {} if task is None or self.session.done else {r['id']: r['name'] for r in task.pending_requests()}

    def _map_wait_requests(self):
        """在本轮计数重置前保存需要等待的申请。空字典表示决定正在同步，None 表示不用等。"""
        if self.control is None or self.chat_only:
            return None
        asked = self._open_map_requests()
        did_other_work = (self.metrics.state.tool_calls or 0) - self._tools_before_turn > self._waiting_tools
        return asked if self._deciding_map_entry or (asked and not did_other_work) else None

    async def _wait_for_map_decision(self, connected, *, asked=None):
        """智能体申请了范围外的地图，刚结束的这一轮又没做别的事：等用户决定，不自动续轮。
        操作员暂停与审批等待各自持有停表原因。暂停时仍处理消息和决定，由外层轮次门禁决定能否恢复。"""
        if asked is None:
            asked = self._map_wait_requests()
        if asked is None:
            return False

        def waiting():
            if not connected() or self._play_stop_requested():
                return False
            # The last request disappears from pending before Bridge acknowledges it.
            if self._deciding_map_entry:
                return True
            return (bool(asked) and not self.pending_messages
                    and not self.note_reminders.has_turn_message() and self._open_map_requests() == asked)

        if not waiting():
            return False
        if asked and not self._deciding_map_entry and asked != self._announced_map_requests:
            names = '、'.join(asked.values())
            print(f'[run] 智能体申请进入范围外的地图（{names}），等用户批准或拒绝', flush=True)
            surface = '专用 HUD' if getattr(self.cfg, '_private_player_control', False) else '控制台'
            self._announced_map_requests = asked
            from .telemetry import publish
            try:
                publish(self.run_dir, 'system:map-wait:' + ':'.join(asked),
                        f'智能体申请进入范围外的地图：{names}。等你在{surface}批准或拒绝，期间不操作游戏，现实用时不走。',
                        role='system', kind='系统')
            except OSError as error:
                print(f'[run] 等待批准的提示未写入 HUD：{error}', flush=True)
        self._map_waiting = True
        self._hold_play_time('map_wait')
        try:
            while waiting():
                if self.control_task is not None and self.control_task.done():
                    await self.control_task
                    break
                await asyncio.sleep(.1)
        finally:
            self._map_waiting = False
            if not (self.stop_requested or self.paused or self.pausing or self.session.done):
                self._release_play_time()
        return True

    def _continue_turn_prompt(self, prepare_text=None):
        from .prompting import continue_play_prompt, controller_turn_prompt
        study = getattr(self, 'study', None)
        if study is not None and not study.ready():
            return controller_turn_prompt(prepare_text or study.reminder(), cfg=self.cfg)
        return continue_play_prompt(self.cfg)
