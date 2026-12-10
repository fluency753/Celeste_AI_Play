"""游戏内 HUD（--hud-mod）：显示内容、画图、共享内存协议与开关默认值。"""
import json
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.run import parse_args
from overlay import modhud
from overlay.modhud import (HEADER_SIZE, IMAGE_MAX, MAPPING_SIZE, OFF_ENABLED, OFF_GLYPHS_N, OFF_HEARTBEAT, OFF_IMG_W,
                            OFF_SEQ, OFF_TIMER_BASE, OFF_TIMER_LIVE, OFF_TIMER_X, OFF_VIEW_W, ModHud, SharedHud,
                            make_atlas, model_key, premultiplied, render, view_model)

CONFIG = json.loads((Path(__file__).resolve().parent.parent / "configs" / "hud.json").read_text(encoding="utf-8"))


def metrics(now, **extra):
    m = {"agent": "dev-ds", "model": "deepseek-flash[1m]", "effort": "xhigh", "effort_pending": "max",
         "status": "thinking", "started_wall": now - 600, "thinking_s": 100.0, "thinking_since_wall": now - 20,
         "tool_s": 50.0, "context_tokens": 950000, "compactions": 2, "deaths": 3, "sim_calls": 4,
         "sim_round_rollouts": 25000, "sim_best_frames": 120, "chapter": "Celeste/1-ForsakenCity", "room": "2",
         "chapter_time_ticks": 123_456_789, "completed_ticks": 500_000_000, "dashes": 0, "max_dashes": 1,
         "live": True, "thought": "贴墙跳上去再冲刺。", "thought_updated_wall": now - 1,
         "splits": [{"chapter": "Celeste/0-Intro", "ticks": 500_000_000}]}
    m.update(extra)
    return m


class ViewModelTests(unittest.TestCase):
    def test_model_catalog_fault_shows_pause_without_default_effort_meter(self):
        now = time.time()
        state = view_model(metrics(now, status='compacting', activity_status='paused',
                                   model_catalog_error='目录缺少当前模型'), CONFIG, [], now)
        self.assertEqual(state.status, '模型目录异常，已暂停')
        self.assertEqual(state.effort_count, 0)
        self.assertIsNone(state.effort)

    def test_current_campaign_map_uses_the_exported_name_for_its_side(self):
        from overlay.server import read_metrics

        now = time.time()
        sid = 'Demo/Maps/Soap'
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            catalog = run / 'campaign_catalog.json'
            catalog.write_text(json.dumps({'maps': [
                {'sid': sid, 'mode': 0, 'name': 'Soap', 'name_zh': '香皂'},
                {'sid': sid, 'mode': 1, 'name': 'Soap Encore'},
            ]}), encoding='utf-8')
            for side, expected_name, expected_room in (
                ('A', '香皂', '香皂'),
                ('B', 'Soap Encore', 'Soap Encore B面'),
                ('C', None, f'{sid} C面'),
            ):
                with self.subTest(side=side):
                    stored = metrics(now, chapter=sid, chapter_side=side)
                    (run / 'metrics.json').write_text(json.dumps(stored), encoding='utf-8')
                    state = read_metrics(run)
                    self.assertEqual(state['chapter'], sid)
                    self.assertEqual(state.get('chapter_display_name'), expected_name)
                    self.assertEqual(view_model(state, CONFIG, [], now).room, expected_room)
            catalog.write_text('{', encoding='utf-8')
            self.assertEqual(read_metrics(run), stored)

    def test_remaining_wall_budget_is_separate_from_game_time(self):
        now = time.time()
        for remaining, expected in ((3722.1, '1:02:03'), (0.1, '0:00:01'), (0, '0:00:00'), (None, None)):
            with self.subTest(remaining=remaining):
                vm = view_model(metrics(now, wall_budget_remaining_s=remaining), CONFIG, [], now)
                stats = {k: v for k, v, _ in vm.stats}
                self.assertEqual(stats.get('剩余预算'), expected)

    def test_unlimited_wall_budget_reads_unlimited_in_both_huds(self):
        from overlay.modhud import UNLIMITED_BUDGET_MINUTES
        now = time.time()
        for minutes, remaining, expected in ((9999999, 599_999_000.0, '不限'), (999999, None, '不限'),
                                              (999998, 3722.1, '1:02:03'), (1000, None, None)):
            with self.subTest(minutes=minutes):
                vm = view_model(metrics(now, budget_s=minutes * 60.0, wall_budget_remaining_s=remaining), CONFIG, [], now)
                self.assertEqual({k: v for k, v, _ in vm.stats}.get('剩余预算'), expected)
        page = (Path(__file__).resolve().parent.parent / "overlay" / "hud.html").read_text(encoding="utf-8")
        self.assertIn(f"const UNLIMITED_BUDGET_MINUTES = {UNLIMITED_BUDGET_MINUTES};", page)
        self.assertNotIn("推演最速", page)

    def test_retry_bubbles_and_metrics_fallback_do_not_reappear(self):
        now = time.time()
        items = [{'id': 'act:1:0', 'text': '原文', 'kind': '尝试'},
                 {'id': 'act:1:1', 'text': '原文（自动重试 1）', 'kind': '尝试'},
                 {'id': 'public:real', 'text': '原文（自动重试 2）', 'kind': '解说'}]
        m = metrics(now, thought='原文（自动重试 2）', formal_thought='原文')
        vm = view_model(m, CONFIG, items, now)
        self.assertEqual([e.text for e in vm.history], ['原文', '原文（自动重试 2）'])
        self.assertEqual(modhud.composed_history([], m), [])  # metrics can arrive before either log
        formal = view_model({**m, 'formal_only': True}, CONFIG, items, now)
        self.assertEqual([e.text for e in formal.history], ['原文'])
        repeated = [{'id': f'act:{i}:0', 'text': '原文', 'kind': '尝试'} for i in range(1, 24)]
        self.assertEqual(modhud.composed_history(repeated, {**m, 'thought': '原文'}), repeated[:1])

    def test_retry_fallback_requires_exact_formal_label_and_does_not_hide_replay(self):
        now = time.time()
        for text, formal in [('普通解说', '原文'), ('原文（自动重试 0）', '原文'),
                             ('原文（自动重试 1）后续', '原文'), ('原文（自动重试 1）', ''),
                             ('原文（自动重试 1）', None)]:
            with self.subTest(text=text, formal=formal):
                self.assertEqual(modhud.composed_history([], metrics(now, thought=text, formal_thought=formal))[-1]['text'], text)
        m = metrics(now, thought='原文（自动重试 1）', formal_thought='原文', replaying=True,
                    live=False, replay_label='原文（自动重试 1）')
        self.assertEqual(modhud.composed_history([], m)[-1]['text'], m['replay_label'])
    def test_actual_side_overrides_official_a_label(self):
        now = time.time()
        for side in ('A', 'B', 'C'):
            with self.subTest(side=side):
                vm = view_model(metrics(now, chapter='Celeste/7-Summit', chapter_side=side), CONFIG, [], now)
                self.assertEqual(vm.room, '7' + side)

    def test_old_design_fields(self):
        now = time.time()
        vm = view_model(metrics(now), CONFIG, [{"id": "a", "text": "进入房间", "kind": "解说", "wall": now - 30}], now)
        self.assertEqual(vm.name, "DeepSeek V4.1 Flash")              # 按模型别名查名字，不显示原始 ID
        self.assertEqual((vm.status, vm.room, vm.room_id), ("思考中", "1A", "2"))
        self.assertEqual(vm.theme, CONFIG["colors"]["dash0"])          # 冲刺用完：蓝发
        self.assertEqual((vm.effort, vm.effort_level, vm.effort_pending), ("xhigh", 3, "→ max"))
        stats = {k: (v, tone) for k, v, tone in vm.stats}
        self.assertEqual(stats["思考"][0], "0:02:00")                  # 100 秒 + 正在思考的 20 秒
        self.assertEqual(stats["上下文"], ("950k", "warn"))
        self.assertEqual(stats["推演路径"][0], "2.5万 条")
        self.assertNotIn("推演最速", stats)                           # 1.44.1 起去掉这一栏
        self.assertEqual(stats["知识库读取"], ("—", "dim"))
        self.assertEqual([e.text for e in vm.history], ["进入房间", "贴墙跳上去再冲刺。"])   # 最新一句补在末尾
        self.assertTrue(vm.history[-1].latest and not vm.history[0].latest)
        self.assertEqual((vm.timer_base, vm.timer_extra, vm.timer_live), (500_000_000, 123_456_789, True))

    def test_compaction_label_takes_precedence_over_replay_without_ticking_paused_thinking(self):
        now = time.time()
        vm = view_model(metrics(now, status="compacting", activity_status="paused", replaying=True), CONFIG, [], now)
        self.assertEqual(vm.status, "压缩上下文")
        self.assertEqual({k: v for k, v, _ in vm.stats}["思考"], "0:01:40")

    def test_context_warning_uses_the_smallest_known_limit(self):
        """上下文到上限的 90% 变橙；上限取执行器报告的窗口、实际压缩窗口与配置阈值中最小的
        （Claude Code 报告的是模型最大上下文，节省上下文把压缩窗口设成 500000 时按 500000 算）。"""
        now = time.time()
        tone = lambda **extra: {k: t for k, _, t in view_model(metrics(now, **extra), CONFIG, [], now).stats}["上下文"]
        self.assertEqual(modhud.context_limit({}, CONFIG), CONFIG["compact_threshold"])
        self.assertEqual(modhud.context_limit({"context_window": 1000000, "compact_window": 500000}, CONFIG), 500000)
        self.assertEqual(modhud.context_limit({"context_window": 272000}, CONFIG), 272000)     # Codex 报告的较小窗口
        self.assertEqual(tone(context_tokens=460000, context_window=1000000, compact_window=500000), "warn")
        self.assertEqual(tone(context_tokens=460000, context_window=1000000), "")
        self.assertEqual(tone(context_tokens=250000, context_window=272000), "warn")

    def test_run_base_resets_stats_except_kb_context_and_compactions(self):
        # 新的一局（续跑追加新计划）开始后：思考、工具、死亡、模拟器调用从 0 起算；上下文、压缩次数、知识库读取不清零
        now = time.time()
        base = {"chapter": "Celeste/2-OldSite", "thinking_s": 60.0, "tool_s": 20.0, "deaths": 2, "sim_calls": 4}
        m = metrics(now, chapter="Celeste/2-OldSite", chapter_base=base, study_s=300.0, piece_done=False)
        vm = view_model(m, CONFIG, [], now)
        stats = {k: v for k, v, _ in vm.stats}
        self.assertEqual(stats["思考"], "0:01:00")                     # 100 − 60 秒 + 正在思考的 20 秒
        self.assertEqual((stats["工具"], stats["死亡"], stats["模拟器调用"]), ("0:00:30", "1 次", "0 次"))
        self.assertEqual((stats["上下文"], stats["压缩"], stats["知识库读取"]), ("950k", "2", "0:05:00"))
        self.assertEqual((vm.timer_base, vm.timer_extra, vm.timer_live), (0, 123_456_789, True))   # 旧主控（没有 game_clock）

    def test_metrics_keep_run_base_across_chapter_changes(self):
        from orchestrator.metrics import Metrics
        with tempfile.TemporaryDirectory() as d:
            mt = Metrics(Path(d) / "metrics.json", "a", "opus", "high", 600)
            mt.update(chapter="Celeste/1-ForsakenCity")
            self.assertIsNone(mt.state.chapter_base)                       # 新运行：从 0 起算
            mt.add(deaths=3, decisions=5, thinking_s=40.0)
            mt.update(chapter="Celeste/2-OldSite", compactions=1)
            self.assertIsNone(mt.state.chapter_base)                       # 换章不清零：一局里一直累计
            mt.update(game_clock={"frames": 600, "committed": 600})
            mt.take_run_base()                                             # 续跑追加新计划：新的一局
            base = mt.state.chapter_base
            self.assertEqual((base["chapter"], base["deaths"], base["decisions"], base["thinking_s"]),
                             ("Celeste/2-OldSite", 3, 5, 40.0))
            self.assertNotIn("compactions", base)
            self.assertNotIn("context_tokens", base)
            self.assertIsNone(mt.state.game_clock)                         # 关卡内时长也从 0 重新算

    def test_timer_shows_level_frames_of_the_run(self):
        now = time.time()
        clock = {"frames": 600, "committed": 600, "session_ticks": 40_000_000, "level": True, "wall": now}
        for extra in ({}, {"chapter_base": {"deaths": 1}}, {"splits": []}):
            with self.subTest(extra=extra):
                vm = view_model(metrics(now, game_clock=clock, **extra), CONFIG, [], now)
                # 10 秒关卡帧：底数先减去取样那一刻的章节计时，桥接在关卡里加上当前章节计时，两次取样之间逐帧走
                self.assertEqual((vm.timer_base, vm.timer_extra, vm.timer_live), (100_000_000 - 40_000_000, 40_000_000, True))
        vm = view_model(metrics(now, game_clock={**clock, "session_ticks": 0, "level": False}), CONFIG, [], now)
        self.assertEqual(vm.timer_base + vm.timer_extra, 100_000_000)      # 不在关卡里：桥接画 底数 + extra

    def test_sim_energy_shows_balance_only(self):
        now = time.time()
        energy = {"balance": 37, "capacity": 100, "rules": "体力上限100……4×额外候选数；最多6条、每条180帧"}
        stats = {k: v for k, v, _ in view_model(metrics(now, sim_energy=energy), CONFIG, [], now).stats}
        self.assertEqual(stats["推演额度"], "37 / 100")                 # 规则说明只在网页 HUD 的悬停提示里
        hidden = {k for k, _, _ in view_model(metrics(now, sim_stats=False), CONFIG, [], now).stats}
        self.assertFalse(hidden & {"模拟器调用", "推演路径", "推演最速", "推演额度"})   # 不能推演时这几栏不显示
        self.assertIn("死亡", hidden)

    def test_chapter_done_stops_live_timer_and_replay_meta(self):
        now = time.time()
        m = metrics(now, chapter="Celeste/0-Intro", replaying=True, replay_round=2, replay_runs=1234,
                    replay_label="试三种起跳")
        vm = view_model(m, CONFIG, [], now)
        self.assertFalse(vm.timer_live)
        self.assertEqual(vm.status, "规划回放")
        self.assertEqual(vm.meta, "第 2 轮规划 · 推演 1,234 条路线 · 试三种起跳")

    def test_timers_do_not_change_the_view_model_identity(self):
        now = time.time()
        a = view_model(metrics(now), CONFIG, [], now)
        b = view_model(metrics(now, chapter_time_ticks=999), CONFIG, [], now)
        self.assertEqual(a, b)            # 章节计时由桥接逐帧画，计时变化不重画卡片

    def test_model_key(self):
        self.assertEqual(model_key("claude-opus-5-5[1m]"), "opus")
        self.assertEqual(model_key("deepseek-flash[1m]"), "deepseek-flash")


class RenderTests(unittest.TestCase):
    def test_game_hud_keeps_status_and_side_when_a_campaign_title_is_long(self):
        now = time.time()
        state = metrics(now, status='net_wait', network_retry_reason='at capacity',
                        model='gpt-6.2-sol', chapter='Demo/Maps/Long', chapter_side='C',
                        chapter_display_name='如果我的“私人车道”让你差点死掉' * 8)
        with patch.object(modhud, 'draw_text', wraps=modhud.draw_text) as draw:
            render(view_model(state, CONFIG, [], now), width=350)
        drawn = [call.args[3] for call in draw.call_args_list]
        self.assertIn('模型容量不足，等待重试', drawn)
        self.assertTrue(any(text.endswith(' C面') for text in drawn))

    def test_card_and_atlas(self):
        now = time.time()
        vm = view_model(metrics(now), CONFIG, [{"id": str(i), "text": "很长的一句解说" * 8, "kind": "解说", "wall": now}
                                               for i in range(8)], now)
        for width in (350, 700):
            card = render(vm, width, CONFIG["colors"])
            self.assertEqual(card.image.width, width)
            self.assertLess(card.image.height, width * 2.6)             # 历史一栏有上限（放得下三条长消息），卡片不会无限长
            short = render(vm, width, CONFIG["colors"], max_height=int(width * 1.5))
            self.assertLessEqual(short.image.height, int(width * 1.5))   # 显示区矮时解说一栏让出高度
            self.assertTrue(0 < card.timer_x < width / 3 and 0 < card.timer_y < card.image.height / 3)
            self.assertEqual(len(premultiplied(card.image)), width * card.image.height * 4)
        atlas = make_atlas(1.0, CONFIG["colors"])
        chars = {(chr(g[0]), g[1]) for g in atlas.glyphs}
        self.assertTrue(all((c, s) in chars for c in "0123456789:." for s in (0, 1)))
        digits = {g[8] for g in atlas.glyphs if chr(g[0]).isdigit() and g[1] == 0}
        self.assertEqual(len(digits), 1)                               # 数字等宽，计时跳动时不抖

    def test_premultiplied_alpha(self):
        from PIL import Image
        image = Image.new("RGBA", (1, 1), (200, 100, 50, 128))
        self.assertEqual(premultiplied(image), bytes([100, 50, 25, 128]))


class SharedMemoryTests(unittest.TestCase):
    def test_publish_protocol(self):
        shared = SharedHud(buffer=bytearray(MAPPING_SIZE))
        shared.publish(b"\x01" * 16, (2, 2), b"\x02" * 8, (2, 1), [(48, 0, 0, 0, 1, 1, 0, -1, 1)], (5, 6), (7, 8))
        buf = shared.buf
        self.assertEqual(struct.unpack_from("<II", buf, 0), (modhud.MAGIC, modhud.LAYOUT_VERSION))
        seq = struct.unpack_from("<q", buf, OFF_SEQ)[0]
        self.assertTrue(seq > 0 and seq % 2 == 0)                       # 偶数：写完了
        self.assertEqual(struct.unpack_from("<iiii", buf, OFF_IMG_W), (2, 2, 2, 1))
        self.assertEqual(struct.unpack_from("<ii", buf, OFF_TIMER_X), (5, 6))
        self.assertEqual(struct.unpack_from("<iii", buf, OFF_GLYPHS_N), (1, 7, 8))
        self.assertEqual(bytes(buf[HEADER_SIZE:HEADER_SIZE + 16]), b"\x01" * 16)
        self.assertEqual(bytes(buf[HEADER_SIZE + IMAGE_MAX:HEADER_SIZE + IMAGE_MAX + 8]), b"\x02" * 8)
        self.assertEqual(struct.unpack_from("<i", buf, OFF_ENABLED)[0], 1)
        shared.timer(10, 20, False)
        self.assertEqual(struct.unpack_from("<qq", buf, OFF_TIMER_BASE), (10, 20))
        self.assertEqual(struct.unpack_from("<i", buf, OFF_TIMER_LIVE)[0], 0)
        shared.disable()
        self.assertEqual(struct.unpack_from("<i", buf, OFF_ENABLED)[0], 0)
        self.assertEqual(struct.unpack_from("<q", buf, OFF_HEARTBEAT)[0], 0)

    def test_redraws_only_when_content_or_size_changes(self):
        now = time.time()
        m = metrics(now, status="executing")
        with tempfile.TemporaryDirectory() as folder:
            shared = SharedHud(buffer=bytearray(MAPPING_SIZE))
            hud = ModHud(Path(folder), shared=shared, metrics=m)
            with patch("overlay.history.read_history", return_value=[]):
                self.assertTrue(hud.tick())
                width = struct.unpack_from("<i", shared.buf, OFF_IMG_W)[0]
                self.assertEqual(width, 350)                            # 显示区大小未知时按 1920 宽
                self.assertFalse(hud.tick())
                m["chapter_time_ticks"] += 10_000_000                   # 只有计时变了：不重画，计时字段照写
                self.assertFalse(hud.tick())
                self.assertEqual(struct.unpack_from("<q", shared.buf, OFF_TIMER_BASE + 8)[0], m["chapter_time_ticks"])
                m["thought"] = "换一条路线"
                self.assertTrue(hud.tick())
                struct.pack_into("<ii", shared.buf, OFF_VIEW_W, 2560, 1440)   # 桥接报告显示区变大
                self.assertTrue(hud.tick())
                self.assertEqual(struct.unpack_from("<i", shared.buf, OFF_IMG_W)[0], round(350 * 2560 / 1920))
            hud.close()
            self.assertEqual(struct.unpack_from("<i", shared.buf, OFF_ENABLED)[0], 0)

    def test_reads_metrics_file_and_hides_until_there_is_one(self):
        with tempfile.TemporaryDirectory() as folder:
            shared = SharedHud(buffer=bytearray(MAPPING_SIZE))
            hud = ModHud(Path(folder), shared=shared)
            with patch("overlay.history.read_history", return_value=[]):
                self.assertFalse(hud.tick())
                self.assertEqual(struct.unpack_from("<i", shared.buf, OFF_ENABLED)[0], 0)
                (Path(folder) / "metrics.json").write_text(json.dumps(metrics(time.time())), encoding="utf-8")
                self.assertTrue(hud.tick())
                self.assertEqual(struct.unpack_from("<i", shared.buf, OFF_ENABLED)[0], 1)


class FlagTests(unittest.TestCase):
    def parse(self, root, *extra):
        argv = ['run', '--engine', 'codex', '--agent', 'test', '--save', 'selected', '--chapter', '0', *extra]
        with patch('orchestrator.config.REPO_ROOT', root), patch.object(sys, 'argv', argv):
            return parse_args()[0]

    def test_mod_hud_is_default_without_live(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertTrue(self.parse(root).hud_mod)
            self.assertFalse(self.parse(root, '--live').hud_mod)
            self.assertTrue(self.parse(root, '--live', '--hud-mod').hud_mod)
            self.assertFalse(self.parse(root, '--no-hud-mod').hud_mod)


class PageVersionTests(unittest.TestCase):
    def test_web_hud_page_version_matches_config(self):
        # 不一致时网页 HUD 每次轮询都会以为自己过期、一直刷新
        import re
        root = Path(__file__).resolve().parent.parent
        page = re.search(r"const PAGE_VERSION = (\d+);", (root / "overlay" / "hud.html").read_text(encoding="utf-8"))
        config = json.loads((root / "configs" / "hud.json").read_text(encoding="utf-8"))
        self.assertEqual(int(page.group(1)), config["page_version"])


if __name__ == "__main__":
    unittest.main()
