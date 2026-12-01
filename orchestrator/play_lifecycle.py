"""Game-side lifecycle decisions shared by model session transports."""
from __future__ import annotations

import time


MAX_IDLE_TURNS = 3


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

    def _continue_turn_prompt(self, prepare_text=None):
        from .prompting import continue_play_prompt, controller_turn_prompt
        study = getattr(self, 'study', None)
        if study is not None and not study.ready():
            return controller_turn_prompt(prepare_text or study.reminder(), cfg=self.cfg)
        return continue_play_prompt(self.cfg)
