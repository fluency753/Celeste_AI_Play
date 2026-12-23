"""Game-side lifecycle decisions shared by model session transports."""
from __future__ import annotations

import asyncio
import time


MAX_IDLE_TURNS = 3
# 一轮里只用过这些工具：看状态、说话、申请地图，没有做别的事
WAITING_TOOLS = frozenset({'observe', 'narrate', 'request_map_entry'})


class PlayLifecycle:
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

    async def _wait_for_map_decision(self, connected):
        """智能体申请了范围外的地图，刚结束的这一轮又没做别的事：等用户决定，不自动续轮。
        等待期间不操作游戏，现实用时停表。申请有了结果、用户发来消息或留言、暂停、停止或执行器断开时返回。
        返回这次有没有等。"""
        asked = self._open_map_requests()
        did_other_work = (self.metrics.state.tool_calls or 0) - self._tools_before_turn > self._waiting_tools
        if not asked or did_other_work or self.control is None or self.chat_only:
            return False

        def undecided():
            return (connected() and not (self.stop_requested or self.paused or self.pausing or self.session.done)
                    and not self.pending_messages and not self.note_reminders.has_user_message()
                    and (self._deciding_map_entry or self._open_map_requests() == asked))

        if not undecided():
            return False
        names = '、'.join(asked.values())
        print(f'[run] 智能体申请进入范围外的地图（{names}），等用户批准或拒绝', flush=True)
        if asked != self._announced_map_requests:
            self._announced_map_requests = asked
            from .telemetry import publish
            try:
                publish(self.run_dir, 'system:map-wait:' + ':'.join(asked),
                        f'智能体申请进入范围外的地图：{names}。等你在控制台批准或拒绝，期间不操作游戏，现实用时不走。',
                        role='system', kind='系统')
            except OSError as error:
                print(f'[run] 等待批准的提示未写入 HUD：{error}', flush=True)
        self._hold_play_time('map_wait')
        while undecided():
            if self.control_task is not None and self.control_task.done():
                await self.control_task
                break
            await asyncio.sleep(.1)
        if not (self.stop_requested or self.paused or self.pausing or self.session.done):
            self._release_play_time()
        return True

    def _continue_turn_prompt(self, prepare_text=None):
        from .prompting import continue_play_prompt, controller_turn_prompt
        study = getattr(self, 'study', None)
        if study is not None and not study.ready():
            return controller_turn_prompt(prepare_text or study.reminder(), cfg=self.cfg)
        return continue_play_prompt(self.cfg)
