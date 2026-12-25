"""游戏会话：通过桥接推进游戏，处理非可控段，记录逐帧日志与决策日志。所有方法都是同步的，由服务端放到线程里调用。"""
from __future__ import annotations

import contextvars
import json
import hashlib
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from xml.etree.ElementTree import ParseError as ET_ERRORS

from .telemetry import publish
from .config import REPO_ROOT, RunConfig, chapter_name, chapter_name_by_id, CHAPTER_SIDS
from .metrics import Metrics
from .run_log import log_exception
from .session_store import load_json, write_json
from .navigation import ChapterNavigation
from .action_policy import BLOCK_STOPS
from .detour import OFFICIAL_MAPS, enabled as detour_enabled, map_label
from .execution import execution_environment, workspace_capabilities, workspace_reference
from .collision_snapshot import current_collision, collision_summary
from .collision_view import render_collision_view
from .observation import chapter_label, enrich_obs, fmt_ticks, skip_opportunity_hint
from .goals import GoalManager
from .modes import act_frame_cap, act_frame_min, is_explore
from .token_menu import TokenMenu, TokenMenuBoundary
from .stop_categories import REASON_MAX_CHARS as STOP_REASON_MAX, load_stop_categories
from .thought import fit_thought
from .workspace_files import tas
from .workspace_setup import install_game_helpers
from .segments import (Piece, checkpoint_name, checkpoint_room, chapters_of, piece_label, pieces_of, plan_has_sides, segment_key,
                       segments_of, split_segments, validate_segments)

sys.path.insert(0, str(REPO_ROOT / "tools"))
from tools.bridge_client import BridgeClient, StepNotSent  # noqa: E402
from cutscene import (skip_by_pause_menu, leave_level_by_pause_menu, pause_blocks_story, story_pending, story_input, story_decision,  # noqa: E402
                      cutscene_skippable)
from tools.enter_save import PANEL_SIDES  # noqa: E402

LETTERS = set("LRUDJXZGTKYVCBPN")    # 桥接认识的全部按键
PLAY_LETTERS = set("LRUDJXZGTKYV")   # 游玩按键（思考僵直时只保持这些）
AGENT_LETTERS = PLAY_LETTERS | {"C"}  # 主控托管模式可用的按键：游玩按键加 C 确认；agent 模式开放桥接的全部按键
DEFAULT_STOP_ON = ["death", "room", "complete"]
CONSOLE_COMMANDS = ("cheat", "hearts")  # console_command 只放行的游戏控制台命令：解锁全部章节与面、设定水晶之心数量
VALID_STOP_ON = {"death", "room", "uncontrollable", "controllable", "land", "refill", "complete", "story_input", "story_decision"}
END_SCENES = {"LevelExit", "AreaComplete", "Overworld", "OverworldLoader"}
ENDING_STUCK_STEPS = 40              # 最终章片尾连续 40 次（每次 30 帧，约 20 秒）画面状态不变就不再空等
FROZEN_GIVE_UP_FRAMES = 600          # 画面冻结等确认时，主控最多推进这么多帧（10 秒，期间每 30 帧按一次确认）就交回
AGENT_STORY_WAIT_FRAMES = 600        # 每次工具调用中，已确认播放阶段的等待总预算；未知状态不推进。
TRANSITION_WAIT_FRAMES = 600         # 一次已核实的入场／重生共享预算，按原生帧累计（约 10 秒）。
PAUSE_WAIT_FRAMES = 180              # auto 模式剧情里游戏暂时不让暂停时，前 3 秒每 10 帧看一次能不能暂停跳过（之后每 30 帧）
MAP_TRANSITION_WAIT_FRAMES = 1200    # 主控托管模式：回地图途中（LevelExit、OverworldLoader、菜单切换）最多空帧等 20 秒，仍未就绪就交回


def _automatic_loader_transition(obs: dict) -> bool:
    return obs.get('scene') == 'OverworldLoader' and (obs.get('reload_boundary') or {}).get('mode') == 'wait'


def _manual_transition_note(obs: dict) -> str | None:
    scene, level = obs.get('scene'), obs.get('level') or {}
    if (obs.get('controllable') or story_input(obs) or obs.get('pauseMenu') or level.get('paused')
            or not (scene in {'LevelEnter', 'IntroVignette'} or (scene == 'Level' and level.get('screenWipe')))):
        return None
    return ('若刚进入获准章节，或刚死亡、换房且仍处于过渡，试玩运行中且无待处理输入时，'
            '可用 act 按当前帧数限制显式推进一小段空输入，用 stop_on 包含 controllable、story_input 和 room。'
            '60 帧约为 1 秒，动画未在一小段内播完很常见。核对新帧与状态，出现输入节点就按节点操作。'
            '只在仍有过渡依据和总推进上限时继续分段。')


@dataclass
class TransitionWait:
    kind: str
    identity: tuple
    epoch: tuple
    start_frame: int
    stalled_at: int | None = None
    evidence: str | None = None

    def progress(self, frame: int) -> dict:
        used = frame - self.start_frame
        return {'kind': self.kind, 'start_frame': self.start_frame, 'frame': frame, 'advanced_frames': used,
                'remaining_frames': 0 if self.stalled_at == frame else max(0, TRANSITION_WAIT_FRAMES - used),
                'stalled': self.stalled_at == frame}


def map_transition(obs: dict) -> bool:
    """离开关卡回地图或地图菜单切换的过渡帧：LevelExit、OverworldLoader，或 Overworld 的菜单正在切换
    （menu.next 非空）、还没有当前菜单。这是导航途中，不是任务结束，也不是可以交给智能体的就绪菜单。"""
    scene = obs.get('scene')
    if scene in {'LevelExit', 'OverworldLoader'}:
        return True
    menu = obs.get('menu') or {}
    return scene == 'Overworld' and (bool(menu.get('next')) or not menu.get('current'))


def summit_epilogue_source(obs: dict) -> dict | None:
    """Bridge attestation bound to the Session created by the native credits."""
    source = obs.get('summitEpilogue') or {}
    level = obs.get('level') or {}
    if (obs.get('scene') in {'LevelEnter', 'Level'}
            and (obs.get('scene') == 'LevelEnter' or (level.get('sid'), level.get('side')) == ('Celeste/8-Epilogue', 'A'))
            and (source.get('sid'), source.get('side')) == ('Celeste/7-Summit', 'A')
            and type(source.get('chapterTimeTicks')) is int and source['chapterTimeTicks'] >= 0):
        return source
    return None


def map_identity(obs: dict):
    """观测里正在玩（或刚结算）的地图：(sid, 面, 是否已通关)；不在关卡或结算画面时为 None。"""
    scene = obs.get('scene')
    if scene == 'Level':
        level = obs.get('level') or {}
        return (level['sid'], level.get('side') or 'A', bool(level.get('completed'))) if level.get('sid') else None
    if scene == 'AreaComplete':
        done = obs.get('completion') or {}
        return (done['sid'], done.get('side') or 'A', True) if done.get('sid') else None
    return None


def awaiting_confirm(obs: dict, *, ending: bool = False) -> bool:
    """关卡画面冻结、角色不可操作，又不是剧情、对白、暂停菜单或转场：例如第一次拿到某章磁带后的"B 面已解锁"、
    吃心后的诗句。游戏在等确认键（MenuConfirm），不按就一直停着，章节计时却照走。
    ending=True：最终章通关后的片尾（completed 已为真）也算。"""
    level = obs.get("level") or {}
    return (obs.get("scene") == "Level" and not obs.get("controllable") and bool(level.get("frozen"))
            and not level.get("inCutscene") and not level.get("skippingCutscene")
            and not level.get("dialogOpen") and not level.get("dialogWaiting")
            and not level.get("paused") and not obs.get("pauseMenu") and not level.get("transitioning")
            and (ending or not level.get("completed")) and not story_input(obs))


IDLE_GIVE_UP_FRAMES = 1800           # 角色不可操作又不在剧情里（见 idle_uncontrolled）时，主控最多自动推进这么多帧（30 秒）就交回
# 玩家操控的不是 Madeline 的房间：(sid, side, room)。5A 镜子后的 void：操控 PlayerSeeker（读方向键与冲刺键），
# Madeline 睡在 Dummy 状态（inControl=false、不在剧情中），桥接按 Madeline 报告"不可操作"
SEEKER_ROOMS = {("Celeste/5-MirrorTemple", "A", "void")}
SEEKER_NOTE = ("这一段操控的是 PlayerSeeker：Madeline 处于 Dummy 状态，桥接按 Madeline 报告不可操作，但这不是剧情。"
               "主控把这一段当作可操作交给你，不再自动推进等 Madeline 恢复控制；按键照常执行（每次至少帧数、思考僵直照常），"
               "PlayerSeeker 的位置在观测的实体里。")
SEEKER_DEATH_NOTE = "这次的 death 事件是 PlayerSeeker 碰到了 Madeline：游戏不计入死亡统计，主控也不计死亡"


def seeker_control(obs: dict) -> bool:
    """SEEKER_ROOMS 里 Madeline 睡着（Dummy）、关卡没有暂停、转场或剧情：这时按键由 PlayerSeeker 读取，主控当作可操作。"""
    if obs.get("scene") != "Level":
        return False
    level = obs.get("level") or {}
    player = obs.get("player") or {}
    if (level.get("sid"), level.get("side"), level.get("room")) not in SEEKER_ROOMS:
        return False
    return (player.get("state") == "Dummy" and not player.get("dead") and not level.get("inCutscene")
            and not level.get("paused") and not obs.get("pauseMenu") and not level.get("transitioning"))


def idle_uncontrolled(obs: dict) -> bool:
    """关卡里 Madeline 活着、不可操作，却不在剧情、对白、暂停菜单或转场里，也不是画面冻结等确认：通常几帧就过去
    （重生、入场动画）。一直这样多半是游戏要你操作别的东西（像 5A 的 PlayerSeeker）或别的意外状态，
    "等到可操作"会空耗章节计时（5A 一次推进 18000 帧，计时白走 5 分钟）。"""
    level = obs.get("level") or {}
    player = obs.get("player") or {}
    return (obs.get("scene") == "Level" and not obs.get("controllable") and bool(player) and not player.get("dead")
            and not level.get("inCutscene") and not level.get("dialogOpen") and not level.get("dialogWaiting")
            and not level.get("paused") and not obs.get("pauseMenu") and not level.get("transitioning")
            and not obs.get("mapPanel") and not level.get("frozen") and not level.get("completed") and not story_input(obs))



def room_transition_pending(obs: dict) -> bool:
    """换房转场进行中：Madeline 活着、不在重生，也没有剧情输入或剧情决策等着。这时主控默认按住出房那一帧的键代为推进。"""
    level = obs.get("level") or {}
    player = obs.get("player") or {}
    return (obs.get("scene") == "Level" and bool(level.get("transitioning")) and bool(player)
            and not player.get("dead") and player.get("state") != "IntroRespawn"
            and not story_pending(obs) and not story_decision(obs))

PROGRESS_EVERY = 6                   # 执行中每 6 帧（0.1 秒）推送一次进度给 HUD
TICKS_PER_FRAME = 170_000              # 游戏每帧按 TimeSpan.FromSeconds(1/60) 计时，取整到 17 毫秒

# 自动重试：计划文件里声明重算程序，死亡或偏离预期时由主控在零网络沙箱里运行它，不唤醒大模型
RETRY_REASONS = {"death", "deviate", "done"}
DEFAULT_RETRY_ON = ("death", "deviate")
MAX_RETRIES = 5
MAX_RETRY_TIMEOUT_S = 60.0

# 思考僵直（探索模式 --stiffness）：冻结期间的思考与工具时间按比例变成下一次 act 前的僵直，期间保持上一帧的按键
STIFF_STOP_ON = ["death", "room", "complete", "uncontrollable"]   # 死亡（立即松开所有按键）、换房间、通关、进入剧情时僵直结束，这次的按键不执行
STIFF_MAX_FRAMES = 60 * 60 * 10                 # 与桥接单次推进的上限相同
TAS_HELD_LETTERS = set("LRUDJKXCZVGH")          # TAS 格式里可以"按住"的游玩按键（暂停 S、重试 Q、日志 N、确认 O 不算）


def held_keys(inputs, consumed: int) -> str | None:
    """按键段里第 consumed 帧（从 1 数）按住的键，例如 "R,G"；空串 = 什么都没按；解析不了时返回 None。"""
    done = 0
    try:
        for segment in inputs or []:
            if isinstance(segment, dict):
                n, keys = int(segment.get("n", 0)), str(segment.get("keys") or "")
            else:
                head, _, keys = str(segment).partition(",")
                n = int(head)
            done += max(0, n)
            if done >= consumed:
                return ",".join(k.strip() for k in keys.split(",") if k.strip())
    except (TypeError, ValueError):
        return None
    return None


def minutes_text(seconds: float) -> str:
    return f"{seconds / 60:.1f} 分钟"


@dataclass
class RetrySpec:
    command: str
    max: int = 3
    timeout_s: float = 20.0
    on: tuple[str, ...] = DEFAULT_RETRY_ON


@dataclass
class PlanSpec:
    inputs: list[str]
    expect: list | None = None
    tolerance: float = 1.0
    stop_on: list[str] | None = None
    retry: RetrySpec | None = None
    text: str = ""          # 计划文件原文，用来判断重算程序有没有改动计划
    input_format: str = 'celeste_ai'
    input_source: dict | None = None


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse_plan(data, text: str = "", max_retries: int = MAX_RETRIES,
               max_timeout_s: float = MAX_RETRY_TIMEOUT_S) -> PlanSpec:
    """计划文件：按键段数组 ["12,R", "1,R,J"]，或对象 {"inputs", "expect", "tolerance", "stop_on", "retry"}。"""
    if isinstance(data, list):
        data = {"inputs": data}
    if not isinstance(data, dict):
        raise ActError('计划文件必须是按键段数组，或含 "inputs" 的对象')
    inputs = data.get("inputs")
    if not isinstance(inputs, list) or not all(isinstance(x, str) for x in inputs):
        raise ActError('计划文件的 "inputs" 必须是按键段数组，例如 ["12,R", "1,R,J"]')
    expect = data.get("expect")
    if expect is not None:
        if not isinstance(expect, list):
            raise ActError('"expect" 必须是数组：每帧一项，null（不检查）、[x, y] 或 [x, y, "状态名"]')
        for i, row in enumerate(expect):
            if row is None:
                continue
            if (not isinstance(row, list) or len(row) < 2 or not _number(row[0]) or not _number(row[1])
                    or (len(row) >= 3 and row[2] is not None and not isinstance(row[2], str))):
                raise ActError(f'"expect" 第 {i + 1} 项格式不对：应为 null、[x, y] 或 [x, y, "状态名"]')
    tolerance = data.get("tolerance", 1.0)
    if not _number(tolerance) or tolerance < 0:
        raise ActError('"tolerance" 必须是非负数（像素）')
    stop_on = data.get("stop_on")
    if stop_on is not None and (not isinstance(stop_on, list) or not all(isinstance(x, str) for x in stop_on)):
        raise ActError('"stop_on" 必须是字符串数组')
    retry = None
    raw = data.get("retry")
    if raw is not None:
        if not isinstance(raw, dict) or not isinstance(raw.get("command"), str) or not raw["command"].strip():
            raise ActError('"retry" 必须是对象，并给出 "command"（在 /workspace 下运行的命令）')
        if len(raw["command"]) > 500:
            raise ActError('"retry.command" 太长（最多 500 字符），请写成脚本')
        count = raw.get("max", 3)
        timeout_s = raw.get("timeout_s", 20)
        on = raw.get("on", list(DEFAULT_RETRY_ON))
        if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= max_retries:
            raise ActError(f'"retry.max" 必须是 1～{max_retries} 的整数')
        if not _number(timeout_s) or not 1 <= timeout_s <= max_timeout_s:
            raise ActError(f'"retry.timeout_s" 必须在 1～{max_timeout_s:g} 秒之间')
        if not isinstance(on, list) or not on or not set(on) <= RETRY_REASONS:
            raise ActError(f'"retry.on" 必须是 {sorted(RETRY_REASONS)} 的非空子集')
        retry = RetrySpec(raw["command"].strip(), count, float(timeout_s), tuple(on))
    try:input_format = tas.check_format(data.get('input_format', 'celeste_ai'))
    except ValueError as exc:raise ActError(str(exc)) from exc
    source = data.get('input_source')
    if source is not None:
        if not isinstance(source, dict) or any(type(source.get(k)) is not int or source[k] < 0 for k in ('offset','total')):
            raise ActError('input_source requires nonnegative integer offset/total')
        locations = source.get('locations')
        if not isinstance(locations, list) or any(not isinstance(row,list) or len(row)!=2 or any(type(v) is not int or v<0 for v in row) for row in locations):
            raise ActError('input_source.locations requires [line, frame_offset] rows')
    return PlanSpec(list(inputs), expect, float(tolerance), stop_on, retry, text, input_format, source)


class ActError(ValueError):
    """动作不合法：退回给智能体重写，不消耗游戏帧。"""


class RequestTicket:
    """One model tool request. Its game input may start only while the request is still valid.

    An executor sets it around a tool call; every wait (locks, planning playback,
    thought lead) happens before the first input, so validity is checked there.
    Once input has started, the rest of the same request keeps its executed range.
    """
    def __init__(self, check, call_id=None, *, trusted_program=False):
        self.check, self.started, self.call_id = check, False, call_id
        self.trusted_program = trusted_program

    def refused(self):
        return None if self.started else self.check()

    def before_input(self):
        if not self.started:
            if reason := self.check():
                raise ActError(reason)
            self.started = True


REQUEST_TICKET = contextvars.ContextVar('celeste_request_ticket', default=None)


class EndingNeedsAgent(RuntimeError):
    """片尾之后游戏进入了另一张需要操作的关卡（例如首次通关 7A 后的终章）：不是主控走不完，而是轮到智能体游玩。"""


@dataclass
class ActOutcome:
    result: dict
    obs: dict
    image_b64: str | None
    game_s: float
    auto_frames: int
    auto_notes: list[str]
    attempts: list[dict] = field(default_factory=list)   # 每次执行与每次重算的摘要（有自动重试时多于一项）


def check_analog_token(token: str) -> None:
    """A:角度（推满的摇杆）或 A:x:y（摇杆原值，各在 -1～1 之间），写法与桥接、预置模拟器一致。"""
    import math
    parts = token[2:].split(':')
    try:
        values = [float(part) for part in parts]
    except ValueError as exc:
        raise ActError(f"摇杆写法错误：{token}（A:角度 或 A:x:y）") from exc
    if len(values) not in (1, 2) or not all(math.isfinite(v) for v in values):
        raise ActError(f"摇杆写法错误：{token}（A:角度 或 A:x:y）")
    if len(values) == 2 and not all(-1.0 <= v <= 1.0 for v in values):
        raise ActError(f"摇杆原值须在 -1～1 之间：{token}")


def expand_inputs(inputs: list[str], max_frames: int, allowed: set[str] = AGENT_LETTERS) -> list[str]:
    """把 ["6,R,J", "10,R"] 展开成逐帧按键文本，并做与桥接一致的校验。"""
    if not isinstance(inputs, list) or not inputs:
        raise ActError("inputs 必须是非空数组，例如 [\"10,R\", \"1,R,J\"]")
    frames: list[str] = []
    for seg in inputs:
        if not isinstance(seg, str):
            raise ActError(f"每段必须是字符串：{seg!r}")
        head, _, keys = seg.partition(",")
        try:
            n = int(head.strip())
        except ValueError as exc:
            raise ActError(f"段 {seg!r} 必须以帧数开头") from exc
        if n < 0:
            raise ActError(f"段 {seg!r} 的帧数不能为负")
        tokens = [t.strip().upper() for t in keys.replace("+", ",").split(",") if t.strip()]
        for t in tokens:
            if t.startswith("A:"):
                check_analog_token(t)
            elif not set(t) <= allowed:
                raise ActError(f"未知按键 {t!r}；可用：{' '.join(sorted(allowed))}，以及 A:角度、A:x:y")
        frames.extend([",".join(tokens)] * n)
        if len(frames) > max_frames:
            raise ActError(f"一次最多推进 {max_frames} 帧，请拆成多次 act")
    if not frames:
        raise ActError("总帧数为 0")
    return frames


class GameSession:
    speedrun_target_ticks: int | None = None
    _ending_pending = False   # 见 __init__
    _ending_agent = False
    _detour = None            # 计划外地图（--allow-detour）：正在玩的非计划地图 {sid, side, completed, deaths}
    _detour_ending = False    # 主控托管模式：计划外地图刚通关，片尾与结算还没走完（这次动作里由 _finish_detour 处理）
    _detour_agent = False     # 计划外地图的片尾主控没能走完，已交给智能体：不再自动推进，回到选章地图或进入新地图时清除
    _detour_notes = ()        # 进出计划外地图、计划外通关时给智能体的说明，附在这次动作或观测的结果后面
    _detour_latched = False   # 本次会话里开关打开过：之后关掉也继续区分计划内外，地图分类不随开关来回变
    _plan_progress_ok = False # 上一次完整观测停在计划章节 A 面的进行中会话里：这一步的进度事件可以跟上它的章节计时

    @property
    def navigation(self):
        # Lightweight consumers can construct a session without opening game logs.
        if not hasattr(self, '_navigation'):
            self._navigation = ChapterNavigation()
        return self._navigation

    @property
    def piece(self):
        return self.navigation.current

    @piece.setter
    def piece(self, value):
        self.navigation.current = value

    @property
    def chapter_queue(self):
        return self.navigation.queue

    @chapter_queue.setter
    def chapter_queue(self, value):
        self.navigation.queue = list(value)

    @property
    def chapter_finished(self):
        return self.navigation.switching

    @chapter_finished.setter
    def chapter_finished(self, value):
        self.navigation.switching = bool(value)

    @property
    def segment_index(self):
        return self.navigation.segment

    @segment_index.setter
    def segment_index(self, value):
        self.navigation.segment = value

    @property
    def _table(self) -> dict:
        """检查点表（按段通关）。"""
        return getattr(self.cfg, "checkpoints", None) or {}

    def __init__(self, cfg: RunConfig, run_dir: Path, metrics: Metrics, *, prepare_workspace=True):
        if (cfg.play_scope == 'visited' or getattr(cfg, 'completion_policy', 'stop') == 'continue') and cfg.cutscene_mode != 'agent':
            raise ValueError('自由探索或通关后继续需要 智能体自理模式，由智能体操作结算与选章')
        self.cfg = cfg
        self.run_dir = run_dir
        self.metrics = metrics
        self.lock = threading.RLock()   # 可重入：推进前检查（录像状态）在持锁时也要向桥接发指令
        self.client: BridgeClient | None = None
        self.done = False
        self.done_reason = ""
        self.user_stopped = False
        self.agent_stop = None
        self._transition_wait: TransitionWait | None = None
        self._transition_observed = None
        self._transition_saved = None
        self._last_stop_evidence = None
        self._stop_confirmation = None
        self._stop_motion_revision = 0
        self.goals = GoalManager(run_dir)
        self.map_task = getattr(cfg, '_map_task_runtime', None)
        self._goal_progress = {}
        self._entered_level = False
        self.start_sid: str | None = None
        self.end_scene: str | None = None
        self.summit_credits_finished = False
        self.summit_epilogue_entered = False
        self.decision_index = 0
        self.container: str | None = None   # 智能体容器（自动重试时在里面运行重算程序）
        self.before_advance = None          # 每次推进游戏前调用（录制时：确认游戏窗口没有最小化）
        self.playback = None                # 规划回放（playback.Playback）：每次执行计划之前把推演过的路线画进游戏
        self.last_obs: dict | None = None   # 最近一次观测（回放用房间边界）
        self.room_entry_frame: int | None = None   # 进入当前房间的那一帧（HUD 的推演最速从这里算起）
        self._last_positions: dict = {}
        self._last_room = None
        self._input_formats = None
        self._raw_stick = None                   # 桥接是否认 A:x:y（hello 的 raw_stick，1.26.0 起）
        self._held_input = ("", "celeste_ai")   # 最近一次真正喂给游戏的那一帧按键与格式（思考僵直时保持它）
        self.token_menu = TokenMenu(self) if getattr(cfg, 'token_drift', False) else None
        self.token_ack_frames, self.token_ack_s = 0, 0.0
        self.token_debt_pending = lambda: 0
        self.token_last_observation = None
        self._freeze_base: tuple[float, float, float] | None = None   # 这次冻结开始时的（思考、工具、压缩）累计
        self.token_motion_epoch = 0
        self.token_observation_required = False
        self.token_change_notice = None
        self._token_death_context = None
        self._token_advancing = False
        self._checkpoint_cleanup = False
        self._token_cancel = threading.Event()
        self.token_guard = lambda: False
        self.replay_stiffness: dict | None = None   # 重放（orchestrator/replay.py）：下一次 act 前按记录僵直
        # Navigation owns the current piece, pending target and entry transition.
        plan = list(cfg.plan) if cfg.plan else [Piece(c) for c in (cfg.chapters or ([cfg.chapter] if cfg.chapter is not None else []))]
        self._navigation = ChapterNavigation.start(plan,
            pending=cfg.cutscene_mode == 'agent' and cfg.resume_pending,
            resume_segment=cfg.resume_segment, previous_sid=self.metrics.state.chapter)
        if cfg.play_scope == 'visited':
            self._navigation = ChapterNavigation()
        # 计划里有 B／C 面：同一章的其他面是另一张地图，按章节＋面区分计划内外（没开计划外地图时也区分，
        # 计划是 4B 时进了 4A 不算完成计划；只有 A 面的计划与原来相同）
        self._side_plan = cfg.play_scope != 'visited' and (plan_has_sides(plan) or bool(getattr(cfg, '_side_plan', False)))
        self.metrics.update(piece_done=False)
        self._pending_complete = cfg.resume_completion_pending
        self.speedrun_target_ticks = (None if cfg.speedrun_summit_epilogue and cfg.chapter == 8
                                      else cfg.speedrun_target_ticks)
        self.speedrun_recording = False
        self.speedrun_recording_uncertain = False
        self.open_speedrun_recording = None
        self.verify_speedrun_capture = None
        if cfg.speedrun_target_ticks is not None:
            self.metrics.update(speedrun_target_ticks=cfg.speedrun_target_ticks,
                                speedrun_summit_epilogue=cfg.speedrun_summit_epilogue)
        if cfg.speedrun_record_on_demand:
            self.metrics.update(speedrun_recording=False)
        # 统计是绕行分类的持久化来源；当前许可关闭不改变已经归属的地图。
        self._detour_latched = cfg.play_scope != 'visited' and bool(
            cfg.resume_detour_classifying or metrics.state.detour_classifying or metrics.state.detour)
        previous_detour = metrics.state.detour if self._detour_latched else None
        self._detour = ({'sid': previous_detour['chapter'], 'side': previous_detour['side'],
                         'completed': bool(previous_detour.get('completed'))} if previous_detour else None)
        self._detour_ending = bool(previous_detour and previous_detour.get('completed')) and cfg.cutscene_mode != 'agent'
        if self._detour_latched:
            self.metrics.update(detour_classifying=True)
        self._ending_pending = False    # 主控托管模式：最终章刚通关，片尾还没走完（这次动作里由 _finish_ending 处理）
        self._ending_agent = False      # 片尾主控没能走完，交给智能体：开放全部按键，回到选章地图才算完成
        self._idle_handover = False     # 不可操作又不在剧情里等满 IDLE_GIVE_UP_FRAMES，已交给智能体（状态变了就清掉）
        self._seeker_act = False        # 这次动作开始时在操控 PlayerSeeker：Madeline 被它碰到的 death 不计死亡
        self._seeker_death = False
        self._frames_log = open(run_dir / "frames.jsonl", "a", encoding="utf-8")
        self._decisions_log = open(run_dir / "decisions.jsonl", "a", encoding="utf-8")
        # 容器方式下，观测与轨迹同时写进智能体的工作区，供它自写的程序读取
        self.workspace: Path | None = cfg.workspace_dir if workspace_capabilities(cfg).workspace_write else None
        from .sim_assist import SimEnergy
        from .sim_assist import AssistRules
        self.assist_rules = AssistRules.of(cfg)
        self.sim_energy = SimEnergy(run_dir / "sim_energy.json", rules=self.assist_rules) if cfg.sim_assist else None
        if self.sim_energy:
            self.metrics.update(sim_energy=self.sim_energy.snapshot())
        if prepare_workspace:
            self.prepare_workspace()

    def prepare_workspace(self):
        cfg = self.cfg
        if self.workspace:
            from .sim_mode import agent_sim
            (self.workspace / "game" / "rooms").mkdir(parents=True, exist_ok=True)
            # 给观众看的展示接口（HUD 进度、轨迹记录），每次运行都换成主控这一版；上次运行留下的进度清掉
            install_game_helpers(self.workspace)
            (self.workspace / "game" / "hud_status.json").unlink(missing_ok=True)
            if not (cfg.sim and cfg.pause_limit):
                (self.workspace / 'game/rounds.json').unlink(missing_ok=True)
            if not agent_sim(cfg):
                (self.workspace / 'game/sim_state.json').unlink(missing_ok=True)

    # ---- 连接与观测 ----

    def connect(self) -> dict:
        self.client = BridgeClient(port=self.cfg.bridge_port, timeout=600)
        self.client.startup_owner_check = getattr(self.cfg, '_startup_owner_check', None)
        hello = self.client.call('hello')
        from .bridge_requirements import require_summit_epilogue
        require_summit_epilogue(self.cfg, hello)
        from .speedrun_goal import require_capture_bridge
        require_capture_bridge(self.cfg, hello)
        self.game_process_id = hello.get('process_id')
        from .bridge_reload import hold_message
        if held := hold_message(hello):
            # A previous controller's reload hold: never activate or send input into it.
            raise RuntimeError(held)
        from .action_policy import require_pico8_guard, require_settings_guard
        require_pico8_guard(hello)
        require_settings_guard(self.cfg, hello)
        self.settings_menu_guard_supported = hello.get('settings_menu_guard') is True
        self.bridge_reload_supported = type(hello.get('bridge_reload')) is int and hello['bridge_reload'] == 1
        self.entry_guard_supported = hello.get('entry_guard') is True
        self.chapter_reset_guard_supported = hello.get('chapter_reset_guard') is True
        self.action_policy_supported = hello.get('action_policy')
        self.map_entry_set_supported = hello.get('map_entry_set') is True
        self.speedrun_practice_supported = hello.get('speedrun_practice_room') is True
        self.speedrun_spawn_selection = hello.get('speedrun_goto_room') is True
        self.practice_savestate_supported = hello.get('practice_savestate') is True
        self.console_commands_supported = list(hello.get('console_commands') or [])
        if self.cfg.play_scope == 'visited' and not self.map_entry_set_supported:
            raise RuntimeError('自由探索需要支持 map_entry_set 的桥接 1.10.0；未发送游戏输入')
        if detour_enabled(self.cfg) and not self.map_entry_set_supported:
            raise RuntimeError('计划外地图需要支持 map_entry_set 的桥接 1.10.0；未发送游戏输入')
        self._watch_game_exit(hello)
        self.client.step_options = self._step_options
        self.client.step_filter = self._token_step_filter
        self.client.after_step = self._after_step
        self.client.cancel_check = self._cancel_bridge_step
        from .chapter_recording import menu_options
        task = getattr(self, "map_task", None)
        reply = self.client.call("activate", entities=False, tiles=False, continuous_music=self.cfg.continuous_music,
                                 **menu_options(self.cfg),
                                 **({'map_task': task.admission()} if task else {}))
        obs = reply["obs"]
        self._restore_held_input(obs.get("frame"))
        if self.cfg.token_drift and self.token_menu is not None:
            self.token_menu.restore(obs)
        self.story_input_supported = 'storyInput' in obs   # 桥接 1.0.3 起才有；中途把剧情切给智能体时也要检查
        if not self.cfg.checkpoints:       # 没有 configs/checkpoints.json：用桥接的检查点表（控制台按段调整要用）
            try:
                if self.client.call("hello").get("checkpoints"):
                    from .segments import table_from_areas
                    self.cfg.checkpoints = table_from_areas(self.client.call("areas").get("areas") or [])
            except Exception:  # noqa: BLE001（只影响按段调整，不影响游玩）
                pass
        if self.cfg.cutscene_mode == 'agent' and 'storyInput' not in obs:
            raise RuntimeError('剧情自动推进需要新版桥接的 storyInput，请更新桥接 Mod 并重启游戏')
        save = (obs.get("save") or {}).get("name")
        if save != self.cfg.save:
            raise RuntimeError(f"当前存档是 {save!r}，与配置的 {self.cfg.save!r} 不一致，拒绝开始")
        slot = (obs.get('save') or {}).get('slot')
        if self.cfg.save_slot is not None and slot != self.cfg.save_slot:
            raise RuntimeError(f'当前存档槽位 {slot} 与指定槽位 {self.cfg.save_slot} 不一致')
        if self.speedrun_target_ticks is not None and slot is None:
            raise RuntimeError('整章速通计时目标需要已核实的存档槽位')
        self.cfg.save_slot = slot
        if task:
            self._commit_map_task(obs, connecting=True)
        if getattr(self.cfg, 'resume_pending', False) and not self.chapter_finished and self._at_planned_epilogue(obs):
            self._navigation = ChapterNavigation.start([self.piece, *self.chapter_queue], pending=True)
        self._restore_transition_wait(obs)
        if self.token_menu is not None and (wait := self._transition_for(obs, remember=False)) and wait.kind == 'respawn':
            self._token_death_context = self._token_context(obs)
            self._set_held_input(('', self._held_input[1]), obs.get('frame'))
            if self.token_menu.state is not None:
                self.token_menu.state['keys'] = ''
                self.token_menu.save()
        if self.cfg.play_scope == 'visited':
            self._bind_visited_maps(obs)
        if obs.get('scene') == 'Level' and not self.chapter_finished and self.piece is not None:
            sid = (obs.get('level') or {}).get('sid')
            # 开了计划外地图时可以停在别的官方地图里续跑：由 _note_map 记为计划外，计划不变
            # （只看计划外地图开关：计划里有 B／C 面本身不放宽这项核对）
            detouring = detour_enabled(self.cfg) or self._detour_latched
            if sid != CHAPTER_SIDS.get(self.piece.chapter) and not detouring and not self._summit_source(obs):
                raise RuntimeError(f'当前地图 {sid} 与指定章节不一致，请自行返回选章地图重新选择')
            side = (obs.get('level') or {}).get('side') or 'A'
            if (self.piece.side != 'A' or (self.speedrun_practice_supported and self._requires_single_run())) \
                    and sid == CHAPTER_SIDS.get(self.piece.chapter) and side != self.piece.side \
                    and not detouring:
                raise RuntimeError(f'当前地图是 {sid} {side} 面，指定的是{piece_label(self.piece, self._table)}：'
                                   '面不一致，请自行返回选章地图重新选择')
        state = self.metrics.state
        if getattr(self.cfg, '_extended_plan', None) and (state.plan_banked_ticks or state.plan_session_ticks):
            # 续跑追加了新计划：上一个计划最后那段会话的计时不累加进新计划的第一截（没开过计划外地图时两项都是 0）
            self.metrics.update(plan_banked_ticks=0, plan_session_ticks=0)
        self._note_map(obs)
        if getattr(self, 'map_task', None):
            self._pending_complete = False
        elif self.speedrun_target_ticks is None:
            self._pending_complete = (self._pending_complete or bool((obs.get('level') or {}).get('completed'))) \
                and not self._in_detour() and not self._invalid_speedrun_time(obs)
        else:
            self._pending_complete = (self._pending_complete and not self._in_detour()
                                      and self._qualified_speedrun_ticks() is not None
                                      and (obs.get('scene') != 'Level' or bool((obs.get('level') or {}).get('completed'))))
        if self.cfg.play_scope not in ('visited', 'map_task') and self.piece is None and not self.chapter_finished:        # 没指定章节（进入选章页当前选中的章节）：按游戏里的章节整章玩
            chapter = next((i for i, s in CHAPTER_SIDS.items() if s == (obs.get('level') or {}).get('sid')), None)
            if chapter is not None:
                self.piece = Piece(chapter)
        parked_menu = getattr(self.cfg, '_parked_source', None) and self._at_chapter_menu(obs)
        timed_result = self.speedrun_target_ticks is not None and self._timed_finish(obs) is not None
        timed_menu = self.speedrun_target_ticks is not None and self._at_chapter_menu(obs)
        task_settlement = task and task.state.get('settling') and obs.get('scene') in END_SCENES | {'LevelExitToLobby'}
        task_loader = task and obs.get('scene') in {'LevelEnter', 'IntroVignette', 'LevelLoader'}
        if obs.get("scene") != "Level" and not obs.get('saveQuitPending') and not (task_settlement or task_loader) and not (self._summit_source(obs) or self._planned_epilogue(obs)) and not parked_menu and not timed_menu and not timed_result and not self._speedrun_retry_ending(obs) and not (self.cfg.cutscene_mode == 'agent' and (
                story_pending(obs) or ((self._pending_complete or self.chapter_finished or self._in_detour()) and obs.get('scene') in END_SCENES)
                or (obs.get('scene') == 'Overworld' and (obs.get('menu') or {}).get('current') in {'OuiChapterSelect','OuiChapterPanel'}))):
            raise RuntimeError(f"当前不在关卡内（scene={obs.get('scene')}），请先进入存档")
        self.navigation.note_scene(obs)
        self.start_sid = ((obs.get('level') or {}).get('sid') or
                          (CHAPTER_SIDS.get(self.cfg.chapter) if self.cfg.play_scope != 'visited' else None) or self.metrics.state.chapter)
        if self.start_sid:self.metrics.update(chapter=self.start_sid,chapter_side=(obs.get('level') or {}).get('side',self.metrics.state.chapter_side))
        if getattr(self.cfg, '_extended_plan', None):
            self.metrics.take_run_base()      # 续跑追加了新计划：新的一局，统计与关卡内时长从这里起算
        self._start_level_clock(obs)
        self._update_metrics_from_obs(obs)
        if self.workspace:
            # 上一次运行留下的观测与动作记录已经过时：先换成当前这一帧，避免智能体在准备阶段读到旧数据
            for stale in ("game/last_act.json", "game/retry.json"):
                (self.workspace / stale).unlink(missing_ok=True)
            reply = self.client.call("observe", image=False, scope="room", fields=True)
            self._write_workspace(self._track_motion(enrich_obs(reply["obs"])))
            self._write_sim_state()
        if self._pending_complete or self._pending_complete != self.cfg.resume_completion_pending:
            self._persist_completion_pending()
        return obs

    def after_bridge_reload(self, obs: dict) -> None:
        """Publish a fresh baseline after the resident core has finished its hold."""
        self._after_state_change(obs)

    def _after_state_change(self, obs: dict, held=('', 'celeste_ai'), *, practice_load=False) -> None:
        with self.lock:
            self.reload_epoch = getattr(self, 'reload_epoch', 0) + 1
            self.reload_observation_required = True
            self.practice_load_observation = practice_load
            self._refresh_state_baseline(obs, held)

    def _refresh_state_baseline(self, obs: dict, held) -> None:
        self._transition_wait = None
        self.last_obs = enrich_obs(obs)
        level = self.last_obs.get('level') or {}
        self._transition_observed = (self._transition_epoch(), self.last_obs.get('scene'),
                                     self._transition_identity(self.last_obs, level),
                                     self.last_obs.get('frame'), level.get('deaths'))
        self._persist_transition_wait({'wait': None}, required=True)
        self._input_formats = None
        self._raw_stick = None
        self._last_positions, self._last_room = {}, None
        self._collision_png = None
        self._held_input = held
        held_path = self.run_dir / 'held_input.json'
        pending = held_path.with_suffix('.reload-tmp')
        try:
            pending.write_text(json.dumps({'keys': held[0], 'input_format': held[1], 'frame': obs.get('frame')}), encoding='utf-8')
            pending.replace(held_path)
        finally:
            pending.unlink(missing_ok=True)
        reset = getattr(self, 'reset_observation_delivery', None)
        if reset:
            reset()
        self._update_metrics_from_obs(self.last_obs)
        if self.workspace:
            game = self.workspace / 'game'
            game.mkdir(parents=True, exist_ok=True)
            for name in ('last_act.json', 'retry.json', 'sim_state.json', 'latest_obs.json', 'collision.json'):
                (game / name).unlink(missing_ok=True)
            # Unlike post-act best-effort output, a reload must not report
            # a fresh baseline while leaving stale files behind on failure.
            self._write_json('game/latest_obs.json', {'decision': self.decision_index, 'obs': self.last_obs})
            self._write_collision_view(self.last_obs)
            self._write_sim_state()

    def acknowledge_reload_observation(self, epoch: int) -> None:
        with self.lock:
            if epoch == getattr(self, 'reload_epoch', 0):
                self.reload_observation_required = False

    def _require_reload_observation(self) -> None:
        if getattr(self, 'reload_observation_required', False):
            if getattr(self, 'practice_load_observation', False):
                raise ActError('练习读档后，请先默认 observe 核对当前状态，再提交新动作或模拟请求。')
            raise ActError('桥接已重载，当前房间和玩家状态可能变化；请先默认 observe 获取新观测，再重新决定动作。旧计划未执行。')

    def _step_options(self):
        options = self._action_step_options()
        options['native_area_entry'] = True
        if getattr(self, 'speedrun_recording', False):
            options['speed'] = 1
        return options

    def _action_step_options(self):
        from .action_policy import require_capability, step_options
        try:
            require_capability({'action_policy': getattr(self, 'action_policy_supported', None)})
        except ValueError as exc:
            raise ActError(str(exc)) from exc
        if self.cfg.play_scope == 'visited':
            if not getattr(self, 'map_entry_set_supported', False) or self.cfg.visited_maps is None or self.cfg.save_slot is None:
                raise ActError('自由探索地图许可尚未核定或桥接不支持，未发送输入')
            return step_options(self.cfg, maps=self.cfg.visited_maps, slot=self.cfg.save_slot)
        if getattr(self, 'map_task', None):
            self._flush_map_task_admission()
            return step_options(self.cfg, slot=self.cfg.save_slot)
        piece = self.navigation.target
        chapter = piece.chapter if piece else self.cfg.chapter
        if (chapter is not None or self.cfg.save_slot is not None) and not self.entry_guard_supported:
            raise ActError('进入地图的目标核验需要桥接 1.0.22，请更新桥接后继续；未发送输入')
        departure = (self.chapter_finished or (self.done and self.done_reason == '分段完成')
                     or bool(self._summit_source(self.last_obs or {})))
        if detour_enabled(self.cfg):
            # 计划外地图：入场只核对存档槽位与官方地图集合（桥接 MapEntryGuard 的 Maps，sid 为空即不限定计划章节）；
            # 计划目标仍由 navigation 持有，入场后按实际观测区分计划内外
            if not getattr(self, 'map_entry_set_supported', False):
                raise ActError('计划外地图需要桥接 1.10.0 的地图集合门禁；未发送输入')
            return self._detour_exit_policy(step_options(self.cfg, maps=OFFICIAL_MAPS, slot=self.cfg.save_slot,
                                                         departure=departure))
        if (piece is not None and getattr(self, 'speedrun_practice_supported', False)
                and self.map_entry_set_supported and self._requires_single_run()):
            return self._detour_exit_policy(step_options(self.cfg, maps=[{'sid': CHAPTER_SIDS[chapter], 'side': piece.side}],
                                                         slot=self.cfg.save_slot, departure=departure))
        return self._detour_exit_policy(step_options(self.cfg, sid=CHAPTER_SIDS.get(chapter), slot=self.cfg.save_slot,
                                                     departure=departure))

    def _detour_exit_policy(self, options):
        """还在计划外地图里（开关可能已经关掉）：暂停菜单的"返回地图"始终可用，让智能体能离开它回到计划章节。"""
        if not self._in_detour():
            return options
        permissions = dict(options['action_policy']['permissions'], return_to_map=True)
        options['action_policy']['permissions'] = permissions
        options['allow_chapter_reset'] = all(permissions.values())
        return options

    def _bind_visited_maps(self, obs):
        from .free_roam import validate_maps
        maps = validate_maps(self.cfg.visited_maps if self.cfg.visited_maps is not None else
                             (obs.get('save') or {}).get('visited_maps'))
        level = obs.get('level') or {}
        identity = (level if obs.get('scene') == 'Level' else
                    (obs.get('reload_boundary') or {}).get('session') if obs.get('scene') in
                    {'LevelEnter', 'IntroVignette', 'LevelLoader', 'LevelExit', 'AreaComplete'} else None)
        if identity is not None and {'sid': identity.get('sid'), 'side': identity.get('side')} not in maps:
            raise RuntimeError('当前关卡不在已核定的自由探索许可内；未发送游戏输入')
        # Persist before exposing any action. A failed write must not publish an
        # in-memory authorization that recovery cannot reproduce.
        path = self.run_dir / 'run_state.json'
        state = load_json(path)
        state['visited_maps'] = maps
        write_json(path, state, indent=2)
        self.cfg.visited_maps = maps

    # ---- 思考僵直（探索模式 --stiffness） ----

    # ---- HUD 主计时：本局在关卡里真正执行的帧（见 MetricsState.game_clock） ----

    @staticmethod
    def _clock_level(obs: dict):
        """观测停在关卡里时：(sid, 面, 章节计时, 帧号)；否则 None。"""
        level = obs.get('level') or {}
        if obs.get('scene') != 'Level' or not level.get('sid'):
            return None
        return (level['sid'], level.get('side') or 'A', int(level.get('chapterTimeTicks') or 0), obs.get('frame'))

    def _start_level_clock(self, obs: dict) -> None:
        """连上游戏时接着本局已核实的帧数（续跑沿用，新的一局从 0 起算），从这一刻的状态开始计。"""
        clock = self.metrics.state.game_clock or {}
        self._clock_committed = int(clock.get('committed') or 0)
        self._clock_at = self._clock_level(obs)
        self._clock_dead = False
        self._clock_progress = self._clock_at[3] if self._clock_at else None
        self._publish_level_clock(self._clock_committed, self._clock_at[2] if self._clock_at else 0, self._clock_at is not None)

    def _publish_level_clock(self, frames: int, session_ticks: int, level: bool) -> None:
        """level：这一刻停在关卡里（网页 HUD 只在关卡里执行时外推，菜单里不走）。"""
        clock = {'frames': int(frames), 'committed': int(getattr(self, '_clock_committed', 0)),
                 'session_ticks': int(session_ticks), 'level': bool(level), 'wall': time.time()}
        self.metrics.update(game_clock=clock)

    def _count_level_frames(self, reply: dict) -> None:
        """每次推进之后（所有经本会话连接的推进：动作、自动推进、菜单宏、片尾）核实关卡里执行了几帧。
        有逐帧轨迹时按帧算：有 Madeline 的帧，加上死亡之后到新角色出现之前的帧（死亡动画仍在关卡里）；
        菜单、地图、加载与结算画面没有角色，不算。没有轨迹的推进（开局菜单宏）只在前后都停在同一关卡会话时整段计入。
        规划回放不推进游戏、不经过 step，本来就不计。"""
        if not hasattr(self, '_clock_committed'):
            return
        result = (reply or {}).get('result') or {}
        obs = (reply or {}).get('obs') or {}
        consumed = int(result.get('consumed') or 0)
        end = self._clock_level(obs)
        rows = result.get('trajectory')
        frames = 0
        if isinstance(rows, list) and rows:
            deaths = sorted(e.get('frame') for e in result.get('events') or []
                            if e.get('type') == 'death' and e.get('frame') is not None)
            dead, index = self._clock_dead, 0
            for row in rows:
                frame = row[0] if row else None
                while index < len(deaths) and frame is not None and deaths[index] <= frame:
                    dead, index = True, index + 1
                if len(row) > 1 and row[1] is not None:
                    frames, dead = frames + 1, False
                elif dead:
                    frames += 1
            self._clock_dead = dead
        elif consumed and self._clock_at and end and self._clock_at[:2] == end[:2] and end[2] >= self._clock_at[2]:
            frames = consumed
        self._clock_committed += frames
        self._clock_at = end
        self._clock_progress = end[3] if end else None
        self._publish_level_clock(self._clock_committed, end[2] if end else 0, end is not None)

    def _level_clock_progress(self, event: dict) -> dict:
        """执行中的进度事件只在关卡里发出：相邻两次相差不超过推送间隔的帧都在关卡里，先估进显示用的帧数，
        推进结束后由 _count_level_frames 按实际结果核实。"""
        if not hasattr(self, '_clock_committed'):
            return {}
        frame, previous = event.get('frame'), getattr(self, '_clock_progress', None)
        clock = self.metrics.state.game_clock or {}
        shown = int(clock.get('frames') or self._clock_committed)
        if frame is not None and previous is not None and 0 < frame - previous <= PROGRESS_EVERY:
            shown += frame - previous
        self._clock_progress = frame
        return {'game_clock': {'frames': shown, 'committed': self._clock_committed,
                               'session_ticks': int(event.get('chapterTimeTicks') or 0), 'level': True, 'wall': time.time()}}

    def _after_step(self, args: dict, reply: dict) -> None:
        """所有推进入口共用：登记原生死亡增量、关卡帧数及最后按住的键。"""
        result = reply.get('result') or {}
        consumed = int(result.get('consumed') or 0)
        loading = int(result.get('loadingFrames') or 0)
        menu = self.token_menu
        if consumed > 0 or loading > 0:
            # Ordinary Token motion can happen while the agent writes a confirmation.
            if not self._token_advancing or result.get('stop') in {
                    'death', 'room', 'complete', 'controllable', 'uncontrollable', 'story_input', 'story_decision', 'native_transition'}:
                self._stop_motion_revision += 1
        if menu is not None:
            original = getattr(self, '_token_original_planned', None)
            if original is not None:
                result.update(bridge_planned=result.get('planned'), planned=original, token_boundary_limited=True)
                self._token_original_planned = None
            self.token_ack_frames += consumed + loading
            started = getattr(self, '_token_step_started', None)
            if started is not None:
                self.token_ack_s += max(0.0, time.monotonic() - started)
        deaths = result.get('registeredDeaths')
        if type(deaths) is int and deaths > 0:
            self.metrics.add(deaths=deaths)
        before_obs = self.last_obs or {}
        obs = reply.get('obs') or {}
        previous_wait = self._transition_wait
        self._ingest_transition(obs, result)
        self._count_level_frames(reply)
        new_respawn = (self._transition_wait is not previous_wait and self._transition_wait is not None
                       and self._transition_wait.kind == 'respawn')
        same_context = self._token_context(before_obs) == self._token_context(obs)
        player = obs.get('player') or {}
        registered_respawn = (same_context and type(deaths) is int and deaths > 0 and not obs.get('controllable')
                              and (obs.get('player') is None or player.get('dead') or player.get('state') == 'IntroRespawn'))
        death = (menu is not None and obs.get('scene') == 'Level'
                 and not (self._seeker_act or seeker_control(before_obs))
                 and (new_respawn or registered_respawn or result.get('stop') == 'death'
                      or any(e.get('type') == 'death' for e in result.get('events') or [])))
        if death:
            self._token_death_context = self._token_context(obs) if same_context else None
            if menu.state is not None:
                menu.state['keys'] = ''
        elif not self.token_after_death(obs):
            self._token_death_context = None
        if menu is not None and consumed:
            before = self._held_input
            if consumed > 1:
                before = self._input_held(args, consumed - 1, obs) or before
            fmt = args.get('input_format', 'celeste_ai')
            if not before[0]:
                before = ('', fmt)  # Neutral has the same meaning in both formats.
            menu.note(obs, before)
            if menu.state is not None:
                # Helpers can return/raise before their outer result writer.
                # Publish every acknowledged menu/recovery boundary once.
                self.last_obs = enrich_obs(obs)
                self.token_last_observation = (self.last_obs, reply.get('image'))
        if death:
            self._set_held_input(('', args.get('input_format') or 'celeste_ai'), obs.get('frame'))
        else:
            self._remember_held_input(args, reply, before_obs=before_obs)
        self._note_first_goal_entry(reply.get('obs') or {})
        self._save_transition_wait(reply.get('obs') or {})
        if getattr(self, 'map_task', None) and obs:
            self._commit_map_task(obs)
            if reason := (getattr(self, '_map_task_scope_fault', None) or getattr(self, '_map_task_sync_fault', None)):
                result['map_task_fault'] = reason

    def _remember_held_input(self, args: dict, reply: dict, *, before_obs=None) -> None:
        """桥接每次推进之后：记下最后真正喂给游戏的那一帧按键（主控的自动推进也算），并存进运行目录供续跑接上。
        停在关卡以外（菜单、加载）时按空帧算；本项目格式只保留游玩按键（确认、返回、暂停、日志不算按住）。"""
        result = (reply or {}).get('result') or {}
        consumed = int(result.get('consumed') or 0)
        if consumed <= 0:
            return
        obs = (reply or {}).get('obs') or {}
        held = self._input_held(args, consumed, obs)
        if held is not None:
            if self.token_after_death(obs):
                frame = obs.get('frame')
                regained_before_last_input = (type(frame) is int and self.token_playable(obs)
                                              and any(event.get('type') == 'controllable'
                                                      and type(event.get('frame')) is int and event['frame'] < frame
                                                      for event in result.get('events') or []))
                if (not self._token_advancing and held[0]
                        and (self.token_playable(before_obs or {}) or regained_before_last_input)):
                    self._token_death_context = None
                else:
                    held = ('', held[1])
            self._set_held_input(held, obs.get('frame'))

    def _input_held(self, args, consumed, obs):
        keys = held_keys(args.get("inputs"), consumed)
        if keys is None:
            return
        fmt = args.get("input_format") or "celeste_ai"
        # 与 expand_inputs 一样规范写法（"+" 分隔、大小写），再只留游玩按键
        tokens = [k.strip().upper() for k in keys.replace("+", ",").split(",") if k.strip()]
        if obs.get("scene", "Level") != "Level":
            tokens, fmt = [], "celeste_ai"
        elif fmt == "celeste_ai":
            tokens = [k if k.startswith('A:') else ''.join(key for key in k if key in PLAY_LETTERS) for k in tokens]
        else:
            tokens = [k for k in tokens if set(k) <= TAS_HELD_LETTERS]
        return ','.join(filter(None, tokens)), fmt

    def token_playable(self, obs):
        from .token_menu import paused_menu
        return (obs.get('scene') == 'Level' and not paused_menu(obs) and not story_pending(obs)
                and not (obs.get('level') or {}).get('skippingCutscene')
                and (bool(obs.get('controllable')) or seeker_control(obs)))

    def _token_context(self, obs):
        return self._transition_epoch(), self._transition_identity(obs, obs.get('level') or {})

    def token_after_death(self, obs):
        return (obs.get('scene') == 'Level' and self._token_death_context is not None
                and self._token_death_context == self._token_context(obs))

    def token_death_recovering(self, obs):
        from .token_menu import paused_menu
        level, player = obs.get('level') or {}, obs.get('player') or {}
        return (self.token_after_death(obs) and not obs.get('controllable') and not paused_menu(obs)
                and not (story_pending(obs) or story_input(obs) or story_decision(obs)
                         or level.get('skippingCutscene') or level.get('transitioning'))
                and (obs.get('player') is None or player.get('dead') or player.get('state') == 'IntroRespawn'
                     or level.get('screenWipe')))

    def _token_step_filter(self, args):
        if not getattr(self, '_token_advancing', False) and (ticket := REQUEST_TICKET.get()) is not None:
            ticket.before_input()   # Raises before anything is sent if the model request has ended.
        menu = self.token_menu
        self._token_original_planned = None
        if menu is not None:
            self._token_step_started = time.monotonic()
        if menu is None or self._token_advancing:
            return args
        obs = menu.latest or self.last_obs or {}
        original = sum(int(part.split(',', 1)[0]) for part in args['inputs'])
        limit = original
        # Native control flags do not change when PlayerSeeker opens a menu.
        # Bound the first possible menu input itself, including aliases/combos.
        offset = 0
        menu_letters = set('SQN' if args.get('input_format') == 'celeste_tas' else 'PN')
        for part in args['inputs']:
            count, _, keys = part.partition(',')
            if int(count) > 0 and any(not token.startswith('A:') and set(token) & menu_letters
                                      for token in keys.upper().replace('+', ',').split(',')):
                limit = min(limit, offset + 1)
                break
            offset += int(count)
        if menu.state is not None:
            if args.get('input_format', 'celeste_ai') != menu.state['input_format']:
                raise ActError('暂停待结算期间须沿用暂停前输入格式；请用原格式取消暂停，不能用菜单切换格式绕过结算。')
            if self.token_playable(obs) and self.token_debt_pending():
                raise TokenMenuBoundary('菜单恢复边界已到，本次后续输入未发送；先结算待补 Token 推进，原计划不自动继续。')
            if obs.get('controllable') and story_pending(obs):
                # Control and story flags can overlap. Check each acknowledged
                # frame so a long plan cannot run beyond the story ending.
                limit = min(limit, 1)
            level = obs.get('level') or {}
            if not obs.get('controllable') and (level.get('sid'), level.get('side'), level.get('room')) in SEEKER_ROOMS:
                limit = min(limit, 1)
        if limit < original:
            remaining, selected = limit, []
            for part in args['inputs']:
                head, separator, keys = part.partition(',')
                count = min(remaining, int(head))
                if count:
                    selected.append(str(count) + (separator + keys if separator else ''))
                remaining -= count
                if not remaining:
                    break
            self._token_original_planned = original
            args = {**args, 'inputs': selected}
        stops = list(args.get('stop_on') or [])
        boundary = ('controllable' if menu.state is not None and obs.get('scene') == 'Level'
                    and not obs.get('controllable') and not seeker_control(obs) else
                    'uncontrollable' if menu.state is not None and obs.get('scene') == 'Level' and obs.get('controllable')
                    and not story_pending(obs) else None)
        if boundary and boundary not in stops:
            stops.append(boundary)
        return {**args, 'stop_on': stops}

    def _set_held_input(self, held: tuple[str, str], frame) -> None:
        """记下并存进运行目录（带当时的帧号，续跑时用来确认游戏停在同一帧）。"""
        self._held_input = held
        try:
            (self.run_dir / "held_input.json").write_text(
                json.dumps({"keys": held[0], "input_format": held[1], "frame": frame}), encoding="utf-8")
        except OSError:
            pass

    def _restore_held_input(self, frame) -> None:
        """续跑：上一段运行保持冻结结束、游戏还停在它最后推进到的那一帧时，接上那时按住的键（桥接仍按着它）。
        交还过控制、或续跑前主控用菜单宏推进过游戏时帧号对不上，按空帧算。"""
        previous = getattr(getattr(getattr(self, "metrics", None), "state", None), "resumed_from", None)
        if not previous:
            return
        ledger = Path(previous) / 'bridge_reload.json'
        if ledger.exists():
            try:
                finished = json.loads(ledger.read_text(encoding='utf-8')).get('phase') == 'finished'
            except (OSError, ValueError, AttributeError):
                finished = False
            if not finished:
                # A failed output refresh may leave the old key file at the
                # same frame. A successor must not replay that pre-reload key.
                self.reload_observation_required = True
                return
        try:
            summary = json.loads((Path(previous) / "summary.json").read_text(encoding="utf-8"))
            data = json.loads((Path(previous) / "held_input.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if summary.get("game_released") is not False or data.get("frame") is None or data.get("frame") != frame:
            return
        self._set_held_input((str(data.get("keys") or ""), str(data.get("input_format") or "celeste_ai")), frame)

    def stiffness_enabled(self) -> bool:
        return bool(getattr(self.cfg, "stiffness", False)) and is_explore(self.cfg)

    def _start_freeze(self) -> None:
        if self.stiffness_enabled():
            self._freeze_base = self.metrics.freeze_counters()

    def _unit_text(self) -> str:
        unit = float(getattr(self.cfg, "stiff_unit_s", 150.0))
        return f"{unit / 60:g} 分钟" if unit >= 60 and (unit * 2) % 60 == 0 else f"{unit:g} 秒"

    def freeze_stats(self) -> dict | None:
        """这次冻结到此刻的思考、工具时间与按规则应僵直多久：思考、工具时间各自满一个计时单位才算，之后按比例。
        上下文压缩（算在思考时间里）扣掉；用户暂停与等待额度本来就不计入思考与工具时间。"""
        if not self.stiffness_enabled() or getattr(self, "_freeze_base", None) is None:
            return None
        think, tool, compact = self.metrics.freeze_counters()
        base_think, base_tool, base_compact = self._freeze_base
        think_s = max(0.0, think - base_think - max(0.0, compact - base_compact))
        tool_s = max(0.0, tool - base_tool)
        unit = float(getattr(self.cfg, "stiff_unit_s", 150.0))
        seconds = ((self.cfg.stiff_think_s * think_s / unit if think_s >= unit else 0.0)
                   + (self.cfg.stiff_tool_s * tool_s / unit if tool_s >= unit else 0.0))
        cap = getattr(self.cfg, "stiff_max_s", None)
        if cap is not None:
            seconds = min(seconds, float(cap))     # 每次最多僵直（可调参数 stiff_max_s）
        frames = min(STIFF_MAX_FRAMES, int(round(seconds * 60)))
        return {"think_s": round(think_s, 1), "tool_s": round(tool_s, 1), "seconds": round(frames / 60, 3),
                "frames": frames}

    def freeze_line(self) -> str:
        """observe 返回开头的一行：这次冻结已累计的时间与预计僵直。"""
        if getattr(self.cfg, 'token_drift', False):
            state = self.metrics.state.token_drift or {}
            return (f"Token 推进：每 {self.cfg.tokens_per_frame} 个输出 token 推进1帧；"
                    f"累计已推进 {state.get('consumed_frames', 0)} 帧，暂停待补 {state.get('deferred_frames', 0)} 帧，余数 {state.get('remainder_tokens', 0)} token。"
                    '游戏可能在规划期间改变；死亡、换房或剧情后须默认 observe 核验。')
        stats = self.freeze_stats()
        if stats is None:
            return ""
        tail = (f"下一次 act 执行前预计僵直 {stats['seconds']:g} 秒（{stats['frames']} 帧）" if stats["frames"]
                else "目前不会僵直")
        return f"思考僵直：这次冻结已思考 {minutes_text(stats['think_s'])}、运行工具 {minutes_text(stats['tool_s'])}，{tail}。"

    def _stiffen(self, stats: dict | None) -> dict:
        """（调用方持有连接锁）按这次冻结的时间先让角色僵直：保持上一帧的按键推进若干帧，不计入 act 的帧数上限。
        死亡（立刻松开所有按键）、换房间、通关、进入剧情或主控请求停止时停下，interrupted=True 表示这次的按键不执行。
        stats 在智能体调用 act 时算好（不含等规划回放放完的时间）；重放时直接给出记录里的僵直。"""
        if not stats:
            return {}
        spent = f"这次冻结思考 {minutes_text(stats.get('think_s', 0))}、运行工具 {minutes_text(stats.get('tool_s', 0))}"
        if stats["frames"] <= 0:
            if getattr(self.cfg, "save_context", False):
                return {}                  # 节省上下文：没有僵直时不写说明（规则在系统提示词里）
            return {"note": f"思考僵直：{spent}，按规则这次不僵直（思考、工具时间各自满 {self._unit_text()}才计）。"}
        last = self.last_obs or {}
        if last.get("scene") != "Level" or not self._agent_controls(last) or story_pending(last):
            self._start_freeze()
            return {"note": f"思考僵直：{spent}，按规则应僵直 {stats['seconds']:g} 秒；角色当前不可操作，这次不僵直。"}
        moved = self._advance_held(stats['frames'], '思考僵直', 'stiff',
                                   (stats['keys'], stats.get('input_format', 'celeste_ai')) if 'keys' in stats else None)
        result, obs, image = moved['result'], moved['obs'], moved['image']
        keys, fmt, used, stop = moved['keys'], moved['input_format'], moved['consumed'], moved['stop']
        held = f"按住上一帧的按键（{keys}）" if keys else "（上一帧没有按键）"
        stop = result.get("stop")
        info = {**{k: stats.get(k) for k in ("think_s", "tool_s", "seconds", "frames")},
                "keys": keys, "input_format": fmt, "consumed": used, "stop": stop}
        if stop == "done" and not self.goals.stop_motion.is_set() and not self.done:
            return {"info": info, "note": f"思考僵直：{spent}，执行你的按键之前先{held}僵直了 {used} 帧（{used / 60:g} 秒）。"}
        why = ("主控已请求停止" if stop == "done" else
               {"death": "死亡，已立刻松开所有按键", "room": "进入了别的房间", "complete": "通关",
                "uncontrollable": "角色失去控制（剧情或转场）", "story_input": "遇到剧情输入节点",
                "story_decision": "遇到剧情决策机会"}.get(stop, f"停下（{stop}）"))
        return {"info": info, "interrupted": True, "result": result, "obs": obs, "image": image,
                "note": f"思考僵直：{spent}，先{held}僵直，第 {used} 帧{why}；这次 act 的按键没有执行。"}

    def _advance_held(self, frames, label, counter, held=None, *, respawning=False):
        """Shared real step, recording, frame clock and stop handling; lock held."""
        keys, fmt = held or self._held_input
        stops = list(STIFF_STOP_ON)
        if counter == 'token' and (respawning or seeker_control(self.last_obs or {})):
            stops.remove('uncontrollable')
            stops.append('controllable')
        if self.cfg.cutscene_mode == "agent":
            stops.append("story_input")
            if fmt != 'celeste_tas':
                stops.append("story_decision")
        if (self.cfg.cutscene_mode == 'agent' and self._pending_complete) or self._speedrun_retry_ending(self.last_obs or {}):
            stops.remove('complete')
        extra = {"input_format": fmt} if fmt != "celeste_ai" else {}
        self.metrics.update(status="executing")
        t0 = time.monotonic()
        try:
            reply = self.client.call("step", inputs=[f"{frames},{keys}" if keys else str(frames)],
                                     stop_on=stops, speed=self._advance_speed(self.cfg.play_speed), image=True, scope="room",
                                     fields=True, entityTrajectory=True, progress=PROGRESS_EVERY,
                                     on_event=self._on_progress, **self._stop_rooms(), **extra)
        except Exception:
            self._start_freeze()           # 不为同一段冻结反复尝试（例如桥接拒绝了按键格式），下一次 act 照常执行
            raise
        game_s = time.monotonic() - t0
        result, obs, image = reply["result"], enrich_obs(reply["obs"]), reply.get("image")
        used = int(result.get("consumed") or 0)
        # 先记游戏推进时间再重置冻结：僵直这段不能算进工具时间
        self.metrics.add(auto_game_s=game_s, **{counter + "_frames": used, counter + "_s": used / 60})
        self._start_freeze()               # 僵直已经执行：即使后面的按键出错，也不会再为同一段冻结僵直一次
        self._log_frames(result, [keys] * used, label, auto=True, input_format=fmt)
        self._note_map(obs)
        self._handle_events(result, obs)
        self._commit_completion(obs)
        self._note_obs_room(obs)
        self.goals.check(self.goal_values(obs))
        return {'result': result, 'obs': obs, 'image': image, 'keys': keys,
                'input_format': fmt, 'consumed': used, 'stop': result.get('stop')}

    def token_frame_step(self, frames, *, deferred=False):
        """A reported usage batch advances only at an authorized action boundary."""
        with self.lock:
            last = self.last_obs or {}
            if (self.done or self.goals.stop_motion.is_set() or not self.token_guard()
                    or getattr(self, 'reload_observation_required', False)):
                return {'consumed': 0, 'stop': 'not_eligible'}
            respawning = self.token_death_recovering(last)
            if not (self.token_playable(last) or respawning):
                return {'consumed': 0, 'stop': 'not_controllable'}
            try:
                self._before_advance()
            except ActError as error:
                return {'consumed': 0, 'stop': 'not_executed', 'reason': str(error)}
            self._token_advancing = True
            try:
                held = self.token_menu.held(last) if deferred else None
                if self.token_after_death(last):
                    held = ('', (held or self._held_input)[1])
                moved = self._advance_held(frames, 'Token 补推进' if deferred else 'Token 推进', 'token', held,
                                           respawning=respawning)
            except StepNotSent as error:
                return {'consumed': 0, 'stop': 'not_executed', 'reason': str(error)}
            finally:
                self._token_advancing = False
            obs = moved['obs']
            self.token_last_observation = (obs, moved['image'])
            self._write_workspace(obs)
            self._update_metrics_from_obs(obs)
            reset = getattr(self, 'reset_observation_delivery', None)
            if reset is not None:
                reset()
            stop = moved['stop']
            continues = (self.token_after_death(obs) and self._token_context(last) == self._token_context(obs)
                         and (stop == 'death' or respawning and stop == 'controllable'))
            if stop != 'done':
                self.token_motion_epoch += 1
                self.token_observation_required = True
                if not continues:
                    self._token_death_context = None
            return {'consumed': moved['consumed'], 'stop': stop, 'continue_neutral': continues,
                    'input_format': moved['input_format'], 'keys': moved['keys'],
                    'after': {'frame': obs.get('frame'), 'scene': obs.get('scene'),
                              **{key: (obs.get('level') or {}).get(key) for key in ('sid', 'room', 'side')},
                              'player': obs.get('player')},
                    'events': moved['result'].get('events', [])}

    def _watch_game_exit(self, hello: dict) -> None:
        """运行中记录游戏进程退出（退出码、时间、Steam 状态，见 game_watch）；只是诊断，失败不影响试玩。"""
        run_dir = getattr(self, 'run_dir', None)
        if run_dir is None:
            return
        watch = getattr(self, 'game_watch', None)
        if watch is None:
            from .game_watch import GameExitWatch
            watch = self.game_watch = GameExitWatch(run_dir, log=lambda line: print(line, flush=True),
                                                    on_exit=self._game_exited)
        watch.attach(hello)

    def _game_exited(self, record: dict) -> None:
        """游戏进程在运行中退出（game_watch 的等待线程里调用）：在 HUD 与控制台的消息栏留一条系统消息。"""
        from .game_watch import EXIT_LOG, exit_text
        from .telemetry import publish
        publish(self.run_dir, f"system:game-exit:{record.get('pid')}:{record.get('exited_at')}",
                f'{exit_text(record)}。主控已无法操作游戏，需要重新启动游戏后续跑；详情见运行目录的 {EXIT_LOG}。',
                role='system', kind='系统')

    def game_exit_notice(self) -> str | None:
        """受监视的游戏进程已经退出、之后没有新的游戏连上时，返回一句说明；否则 None。"""
        record = getattr(getattr(self, 'game_watch', None), 'gone', None)
        if record is None:
            return None
        from .game_watch import exit_text
        return exit_text(record)

    def close(self, release: bool = True) -> None:
        """试玩结束交还控制；release=False 仅供明确需要保留接管的内部调试使用。"""
        with self.lock:
            self._prediction_worker_closed = True
            worker = getattr(self, '_prediction_worker', None)
            self._prediction_worker = None
            client, self.client = self.client, None
        try:
            if client:
                try:
                    if release:
                        client.call("deactivate")
                finally:
                    client.close()
        finally:
            try:
                watch = getattr(self, 'game_watch', None)
                if watch is not None:
                    watch.close()
                self._frames_log.close()
                self._decisions_log.close()
            finally:
                if worker is not None:
                    worker.close()

    def bridge_call(self, cmd: str, **args) -> dict:
        """主控其他部分（如录制）向桥接发指令：与智能体的动作互斥，共用同一个连接（桥接只接受一个连接）。"""
        with self.lock:
            return self.client.call(cmd, **args)

    def observe(self) -> tuple[dict, str | None]:
        """当前观测。剧情交给智能体时，若剧情还没到输入节点，先自动播放到节点（与 act 之后相同：检查停止目标，
        章节通关时进入下一章）；主控的说明放在 observe_notes 里，由 observe 工具一并返回。"""
        notes: list = []
        if getattr(self, "_freeze_base", None) is None:
            self._start_freeze()           # 本次运行第一次调用游戏工具：第一次冻结从这里算起（不算准备阶段）
        with self.lock:
            reply = self.client.call("observe", image=True, scope="room", fields=True)
            obs, image = enrich_obs(reply["obs"]), reply.get("image")
            self._ingest_transition(obs)
            if getattr(self, 'practice_load_unconfirmed', False):
                self._refresh_state_baseline(obs, (reply['held_keys'], reply['input_format']))
                self.practice_load_unconfirmed = False
            self._commit_completion(obs)
            reload_observation = getattr(self, 'reload_observation_required', False)
            if not reload_observation and not self.done:
                self._note_first_goal_entry(obs)
            may_advance = (not reload_observation and not obs.get('mapPanel') and not self.done and not self.goals.stop_motion.is_set()
                           and not getattr(self, '_map_task_scope_fault', None) and not getattr(self, '_map_task_sync_fault', None))
            level = obs.get('level') or {}
            if (may_advance and self.cfg.cutscene_mode == 'agent' and obs.get('input_format') != 'celeste_tas'
                    and (level.get('skippingCutscene') or story_pending(obs)
                         or not self.token_death_recovering(obs) and self._transition_for(obs))):
                obs, image, _, notes = self._auto_advance(obs, image)
                self.goals.check(self.goal_values(obs))
            elif (may_advance and self.cfg.cutscene_mode == 'auto' and obs.get('scene') == 'Level'
                  and (level.get('inCutscene') or level.get('skippingCutscene')
                       or (obs.get('pauseHint') and obs.get('input_format') != 'celeste_tas'))
                  and not self._ending_agent and not self._ending_pending):
                # 自动跳过剧情：剧情（含跳过的淡出）还没结束就先推进完，不让智能体看着黑屏或剧情画面判断
                obs, image, _, notes = self._auto_advance(obs, image)
                self.goals.check(self.goal_values(obs))
            if (not reload_observation and self._ending_pending
                    and not self.done and not self.goals.stop_motion.is_set()):
                obs, image, more = self._finish_ending()
                notes = [*notes, *more]
            if self.speedrun_target_ticks is not None and not self.done and self._speedrun_retry_ending(obs):
                note = self._speedrun_retry_note(obs)
                if note not in notes:
                    notes.append(note)
            if not reload_observation and self._detour_ending and not self.done and not self.goals.stop_motion.is_set():
                obs, image, more = self._finish_detour()
                notes = [*notes, *more]
            if not reload_observation and self.chapter_finished and not self.done and not self.goals.stop_motion.is_set():
                obs, image, more = self._enter_next_chapter(obs)
                notes = [*notes, *more]
            if reload_observation:
                self._note_map(obs)
            else:
                self._commit_completion(obs)
            notes = [*notes, *self._take_detour_notes()]
            self._write_sim_state()
            if may_advance and not notes and self.cfg.cutscene_mode == 'agent':
                if note := _manual_transition_note(obs):
                    notes.append(note)
            if (note := self._completion_panel_note(obs)) and note not in notes:
                notes.append(note)
        if self.cfg.play_scope == 'visited':
            from .free_roam import instructions
            notes.append(instructions(self.cfg))
        self.observe_notes = [str(n) for n in notes]
        obs = self._track_motion(enrich_obs(obs))
        self._update_metrics_from_obs(obs)
        self._write_workspace(obs)
        return obs, image

    def _track_motion(self, obs: dict) -> dict:
        """与上一次暂停时比较，给移动过的实体标上位移 moved = [dx, dy]（同一房间内按编号对照）。"""
        level = obs.get("level") or {}
        key = (level.get("sid"), level.get("room"))
        last = self._last_positions if getattr(self, "_last_room", None) == key else {}
        current = {}
        for e in obs.get("entities") or []:
            if "id" not in e:
                continue
            current[e["id"]] = (e["x"], e["y"])
            if e["id"] in last:
                dx, dy = e["x"] - last[e["id"]][0], e["y"] - last[e["id"]][1]
                if dx or dy:
                    e["moved"] = [round(dx, 2), round(dy, 2)]
        self._last_positions, self._last_room = current, key
        return obs

    # ---- 工作区数据 ----

    def _plan_path(self, plan_file: str) -> Path:
        if not self.workspace:
            raise ActError("本次运行没有工作区，不能使用 plan_file，请直接传 inputs")
        rel = plan_file.strip()
        if rel.startswith("/workspace/"):
            rel = rel[len("/workspace/"):]
        path = (self.workspace / rel).resolve()
        if self.workspace.resolve() not in path.parents:
            raise ActError(f"plan_file 必须在 /workspace 下：{plan_file}")
        return path

    def resolve_plan_file(self, plan_file: str) -> PlanSpec:
        """读取工作区里的计划文件（格式见 parse_plan 与知识库 game_data.md）。"""
        path = self._plan_path(plan_file)
        if not path.is_file():
            raise ActError(f"找不到计划文件 {plan_file}")
        try:
            text = path.read_text(encoding="utf-8")
            data = json.loads(text)
        except (OSError, ValueError) as exc:
            raise ActError(f"计划文件不是合法的 JSON：{exc}") from exc
        return parse_plan(data, text, self.cfg.retry_max, self.cfg.retry_timeout_max_s)

    def _write_json(self, rel: str, data) -> None:
        path = self.workspace / rel
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    def _write_workspace(self, obs: dict, act_record: dict | None = None) -> None:
        self._save_transition_wait(obs)
        self.last_obs = obs
        if getattr(self, 'token_menu', None) is not None:
            self.token_menu.latest = obs
        self._transition_for(obs)
        if not self.workspace:
            return
        try:
            self._write_json("game/latest_obs.json", {"decision": self.decision_index, "obs": obs})
            level = obs.get("level") or {}
            if level.get("room") is not None and obs.get("tiles"):
                sid = str(level.get("sid", "unknown")).replace("/", "_")
                room_rel = f"game/rooms/{sid}__{level['room']}.json"
                if not (self.workspace / room_rel).exists():
                    self._write_json(room_rel, {"decision": self.decision_index, "obs": obs,
                                               "snapshot": {"historical": True, "kind": "first_observation", "frame": obs.get('frame')}})
            self._write_chapter_map(level)
            if act_record is not None:
                self._write_json("game/last_act.json", act_record)
        except OSError:
            pass  # 工作区写入失败不影响游戏推进
        try:
            # 碰撞图最后写、单独兜底：它出错（文件被占用、画图异常）不能连带 last_act.json 与房间快照没写，
            # 也不能在已经推进了帧之后让这次 act 报错
            self._write_collision_view(obs)
        except Exception as exc:  # noqa: BLE001
            print(f"[collision] 写碰撞图失败：{exc}", flush=True)

    def _write_chapter_map(self, level: dict) -> None:
        """速通模式：第一次在某章某一面得到观测时，把整章地图写进 game/map/（见 chapter_map.py）。每章每面只试一次。"""
        from . import chapter_map
        sid, side = level.get('sid'), level.get('side')
        if not (sid and side in ('A', 'B', 'C') and chapter_map.wanted(self.cfg)):
            return
        tried = getattr(self, '_chapter_maps_tried', None)
        if tried is None:
            tried = self._chapter_maps_tried = set()
        if (sid, side) in tried:
            return
        tried.add((sid, side))
        path, error = chapter_map.export(self.cfg, self.workspace, sid, side)
        if error:
            print(f"[map] {sid} {side}：{error}", flush=True)
        elif path is not None:
            print(f"[map] 整章地图已写入 {chapter_map.relative_path(sid, side)}", flush=True)

    def collision_png(self, obs: dict) -> bytes | None:
        """这一帧的分色碰撞图：同一帧只画一次（写工作区与工具结果共用）。"""
        if not self.cfg.images:
            return None
        cached = getattr(self, '_collision_png', None)
        if cached is not None and cached[0] is obs:
            return cached[1]
        png = render_collision_view(obs)
        self._collision_png = (obs, png)
        return png

    def _write_collision_view(self, obs: dict) -> None:
        """Publish a same-frame snapshot and an immutable image reference, not a cross-frame cache."""
        directory = self.workspace / 'game' / 'collision'
        manifest = self.workspace / 'game' / 'collision.json'
        previous_image = None
        try:
            previous_image = json.loads(manifest.read_text(encoding='utf-8')).get('image')
        except (OSError, ValueError):
            pass
        png = self.collision_png(obs)
        image = None
        if png is not None:
            directory.mkdir(exist_ok=True)
            name = f"{obs['frame']}-{hashlib.sha256(png).hexdigest()[:16]}.png"
            destination = directory / name
            if not destination.exists():
                temporary = destination.with_suffix('.tmp')
                temporary.write_bytes(png)
                temporary.replace(destination)
            image = 'game/collision/' + name
        self._write_json('game/collision.json', {'collision': current_collision(obs),
                         'collisionNote': collision_summary(obs), 'image': image,
                         'imageRetention': 'current_and_previous; reread this manifest if the image no longer exists'})
        # One-generation grace only: older readers must reload the current manifest after a missing image.
        keep = {Path(p).name for p in (image, previous_image) if isinstance(p, str)}
        if directory.exists():
            for path in directory.glob('*.png'):
                if path.name not in keep:
                    path.unlink(missing_ok=True)

    def _write_sim_state(self) -> None:
        """开放 /sim 时写当前帧的场景。主控限额预测使用自己的私有快照。"""
        from .sim_mode import agent_sim
        if not (agent_sim(self.cfg) and self.workspace):
            return
        path = self.workspace / "game" / "sim_state.json"
        try:
            reply = self.client.call("sim_state", margin=4)
            tmp = path.with_suffix(".tmp")
            payload = json.dumps(reply['state'], ensure_ascii=False, separators=(',', ':'))
            tmp.write_text(payload, encoding='utf-8')
            tmp.replace(path)
            if getattr(self.cfg, 'sim_relay', False):
                from .snapshot_identity import snapshot_identity
                # 回放核对键：摘要不计游戏全局帧号与实体编号（见 snapshot_identity），帧号另记，核对快照仍是游戏当前这一帧。
                # 先清掉旧摘要再换帧号，读核对键的线程不会把旧摘要配上新帧号
                self.sim_snapshot_digest = None
                self.sim_snapshot_frame = reply['state'].get('frame')
                self.sim_snapshot_digest = snapshot_identity(reply['state'])
                try:
                    write_json(self.run_dir / 'sim_private' / 'relay_snapshot.json', self.sim_snapshot_digest)
                except OSError:
                    self.sim_snapshot_digest = None
        except Exception:
            self.sim_snapshot_digest = None
            path.unlink(missing_ok=True)

    # ---- 动作 ----

    def act_limit_settings(self) -> dict:
        from .tuning import BY_KEY
        key = 'explore_act_frames' if is_explore(self.cfg) else 'max_frames_per_act'
        item = BY_KEY[key]
        return {'key': key, 'frames': act_frame_cap(self.cfg), 'min_frames': act_frame_min(self.cfg),
                'min': item.low, 'max': item.high}

    def update_playback(self, enabled: bool) -> str:
        playback = self.playback
        if playback is None or not playback.collect:
            raise ActError('当前没有可切换的规划回放')
        if not enabled:
            playback.disable_requested.set()
        try:
            with self.lock:
                if self.done or self.goals.stop_motion.is_set():
                    raise ActError('试玩已结束，不能切换规划回放')
                if enabled != playback.enabled:
                    path = self.run_dir / 'run_state.json'
                    state = load_json(path)
                    state['playback'] = enabled
                    write_json(path, state, indent=2)
                    playback.set_enabled(enabled)
                    self.cfg.playback = enabled
                if not enabled:
                    try:
                        self.client.call('playback_clear')
                    except (OSError, RuntimeError) as exc:
                        return f'规划回放已关闭，画面清理未确认：{exc}'
                return '规划回放已打开' if enabled else '规划回放已关闭'
        finally:
            playback.disable_requested.clear()

    def update_act_limit(self, data: dict) -> dict:
        """Apply the current mode's action cap only after its resume state is durable."""
        from .tuning import coerce, overrides, DEFAULTS
        if not isinstance(data, dict) or set(data) != {'frames'} or type(data['frames']) is not int:
            raise ValueError('动作帧数上限须为整数 frames')
        with self.lock:
            if self.done or self.goals.stop_motion.is_set():
                raise ActError('试玩已结束，不能修改动作帧数上限')
            settings = self.act_limit_settings()
            key = settings['key']
            frames = coerce(key, data['frames'])
            if frames == settings['frames']:
                return {**settings, 'changed': False}
            state_path = self.run_dir / 'run_state.json'
            state = load_json(state_path) if state_path.exists() else {}
            tuning = {**overrides(self.cfg), key: frames}
            state['tuning'] = {name: value for name, value in tuning.items() if value != DEFAULTS[name]}
            write_json(state_path, state, indent=2)
            setattr(self.cfg, key, frames)
            self.cfg.tuning = state['tuning']
            return {**self.act_limit_settings(), 'changed': True}

    def update_simulation(self, data: dict) -> dict:
        from dataclasses import fields
        from .sim_assist import AssistRules
        from .tuning import coerce, check_relations, overrides
        if not isinstance(data, dict) or set(data) - {'rules', 'balance'} or not data:
            raise ValueError('推演设置只接受 rules 和 balance')
        proposed = data.get('rules', {})
        allowed = {'assist_' + item.name for item in fields(AssistRules)}
        if not isinstance(proposed, dict) or set(proposed) - allowed:
            raise ValueError('包含未知推演参数')
        changes = {key: coerce(key, value) for key, value in proposed.items()}
        with self.lock:
            if not self.sim_energy or self.done or self.goals.stop_motion.is_set():
                raise ActError('当前未在进行有限模拟辅助试玩，不能修改推演设置')
            values = {key: getattr(self.cfg, key) for key in allowed}
            values.update(changes)
            check_relations({**getattr(self.cfg, 'tuning', {}), **values})
            rules = AssistRules(**{item.name: values['assist_' + item.name] for item in fields(AssistRules)})
            balance = data.get('balance')
            if 'balance' in data and (type(balance) is not int or not 0 <= balance <= rules.capacity):
                raise ValueError('当前额度须为0到体力上限之间的整数')
            previous_rules = self.assist_rules
            previous_balance = self.sim_energy.snapshot()['balance']
            snapshot = self.sim_energy.reconfigure(rules, balance)
            state_path = self.run_dir / 'run_state.json'
            try:
                state = load_json(state_path) if state_path.exists() else {}
                tuning = {**overrides(self.cfg), **values}
                from .tuning import DEFAULTS
                state['tuning'] = {key: value for key, value in tuning.items() if value != DEFAULTS[key]}
                write_json(state_path, state, indent=2)
            except Exception:
                self.sim_energy.reconfigure(previous_rules, previous_balance)
                raise
            for key, value in values.items():
                setattr(self.cfg, key, value)
            self.cfg.tuning = state['tuning']
            self.assist_rules = rules
            self.metrics.update(sim_energy=snapshot)
            return snapshot

    def simulate(self, request: dict) -> dict:
        self._require_reload_observation()
        from .simulation import predict
        return predict(self, request)

    def act(self, inputs: list[str] | None, thought: str, stop_on: list[str] | None,
            plan_file: str | None = None, input_format: str | None = None,
            transition_input: str | None = None) -> ActOutcome:
        self._require_reload_observation()
        if transition_input not in (None, 'hold', 'plan'):
            raise ActError('transition_input 须为 hold 或 plan')
        if self.done:
            raise ActError(f"本次试玩已结束（{self.done_reason}），请结束本轮。")
        if plan_file:
            if inputs:
                raise ActError("inputs 与 plan_file 只能二选一")
            plan = self.resolve_plan_file(plan_file)
        else:
            plan = PlanSpec(inputs=inputs) if isinstance(inputs, list) else PlanSpec(inputs=[])
        if input_format is not None:
            try:tas.check_format(input_format)
            except ValueError as exc:raise ActError(str(exc)) from exc
            if plan_file and isinstance(json.loads(plan.text), dict) and 'input_format' in json.loads(plan.text) and plan.input_format != input_format:
                raise ActError('input_format 与计划文件声明不一致')
            plan = replace(plan, input_format=input_format)
        # plan：换房转场、暂停菜单与保存并退出期间也按这次的按键执行（不在失去控制的那一帧强制停下），按键在转场中途用完时交回，
        # 不由主控按住出房那一帧的键推进；TAS 格式本来就不代按转场，plan 只去掉强制的失控截断
        plan_transitions = transition_input == 'plan'
        thought = (thought or "").strip()
        if not thought:
            raise ActError("thought 不能为空：用一两句话说明这段操作的意图")
        thought, thought_note = fit_thought(self.cfg, thought)     # 超长不退回：照常执行，显示截短后的
        forced: list[str] = []          # 剧情交给智能体时强制加的截断条件（自动重试重算计划后也保留）
        if self.cfg.cutscene_mode == 'agent':
            last = self.last_obs or {}
            level = last.get('level') or {}
            if (plan.input_format != 'celeste_tas' and level.get('skippingCutscene')
                    and not (level.get('paused') or last.get('pauseMenu') or story_input(last))):
                raise ActError('剧情仍在跳过，本次按键未发送。请用 observe 或 cutscene(action="watch") 等待恢复控制。')
            forced.append('story_input')
            if plan.input_format != 'celeste_tas':
                forced.append('story_decision')
            if (self.last_obs or {}).get('controllable') and not plan_transitions:
                forced.append('uncontrollable')
            elif story_input(self.last_obs or {}) == 'tutorial':
                forced.append('controllable')
        stop = self._stop_list(stop_on or plan.stop_on, forced)
        if self.token_menu is not None and self.token_menu.state is not None:
            if plan.input_format != self.token_menu.state['input_format']:
                raise ActError('暂停待结算期间须沿用暂停前输入格式；请用原格式取消暂停后再切换格式。')
        frames = self._check_plan(plan)
        pre_notes: list[str] = [thought_note] if thought_note else []
        if plan.retry and self.cfg.pause_limit:
            # 每次尝试都要由智能体自己想过、带一句新的思考语句发起，所以不自动重试
            plan = replace(plan, retry=None)
            pre_notes.append("本次运行关闭了自动重试，计划里的 retry 被忽略")
        environment = execution_environment(self.cfg)
        if plan.retry and not environment.can_run_program(self.container):
            raise ActError("当前执行环境不能运行自动重试程序，请去掉计划里的 retry")
        if plan.retry and environment.local_files and not getattr(REQUEST_TICKET.get(), 'trusted_program', False):
            raise ActError('本机计划重算需要主控验证调用来源。请在当前执行器自行运行重算程序，或配置受信的本机工具连接。')
        plan_path = None
        if plan_file:
            rel = self._plan_path(plan_file).relative_to(self.workspace.resolve())
            plan_path = workspace_reference(self.cfg, self.workspace, *rel.parts)

        # 冻结在智能体调用 act 时结束：先算好僵直（不含等规划回放放完、等 HUD 换思考的时间）
        stiff_stats, self.replay_stiffness = (getattr(self, 'replay_stiffness', None) or self.freeze_stats()), None
        self.decision_index += 1
        start_room = self.metrics.state.room
        attempts: list[dict] = []
        total_game_s, total_auto, notes = 0.0, 0, list(pre_notes)
        attempt = 0
        while True:
            label = thought if attempt == 0 else f"{thought}（自动重试 {attempt}）"
            result, obs, image, game_s, auto_frames, auto_notes = self._execute(
                plan, frames, label, stop, plan_file, attempt, stiff_stats, plan_transitions=plan_transitions)
            total_game_s += game_s
            total_auto += auto_frames
            notes.extend(auto_notes)
            attempts.append({"kind": "execute", "attempt": attempt, "stop": result["stop"],
                             "consumed": result["consumed"], "planned": result["planned"],
                             "inputs": list(plan.inputs), "input_format": plan.input_format,
                             "input_source": plan.input_source,
                             "deviation": result.get("deviation")})
            retry = plan.retry
            reason = result["stop"]
            if result.get("stiffness_interrupted") or result.get('token_boundary_limited'):
                break                      # 僵直被死亡、换房等打断：这次 act 的按键（含自动重试）都不执行
            if (self.done or result.get('map_task_fault') or retry is None or attempt >= retry.max or reason not in retry.on
                    or not obs.get("controllable") or (obs.get("level") or {}).get("room") != start_room):
                break
            # 在零网络沙箱里运行智能体的重算程序，它应当改写同一个计划文件
            attempt += 1
            self.metrics.update(status="retrying")
            self._write_json("game/retry.json", {
                "decision": self.decision_index, "attempt": attempt, "max": retry.max, "reason": reason,
                "plan_file": plan_path,
                "deviation": result.get("deviation"), "events": result.get("events"),
                "consumed": result["consumed"], "planned": result["planned"],
            })
            program = environment.run_program(self.workspace, self.container, retry.command, retry.timeout_s, env={
                "CELESTE_RETRY_ATTEMPT": attempt, "CELESTE_RETRY_REASON": reason,
                "CELESTE_RETRY_FILE": workspace_reference(self.cfg, self.workspace, 'game', 'retry.json'),
                "CELESTE_PLAN_FILE": plan_path,
            })
            self.metrics.add(retries=1, replan_s=program.seconds)
            record = {"kind": "replan", "attempt": attempt, "reason": reason, "seconds": round(program.seconds, 2),
                      "returncode": program.returncode, "timed_out": program.timed_out}
            attempts.append(record)
            if not program.ok:
                record["error"] = (program.stderr or program.stdout)[-600:]
                break
            try:
                new_plan = self.resolve_plan_file(plan_file)
                if new_plan.input_format != plan.input_format:
                    raise ActError('重试计划不能改变 input_format')
                if new_plan.text == plan.text:
                    record["error"] = "重算程序没有改动计划文件"
                    break
                new_plan = self._pad_retry_plan(new_plan)
                frames = self._check_plan(new_plan)
                new_stop = self._stop_list(stop_on or new_plan.stop_on, forced)
            except ActError as err:
                record["error"] = f"重算后的计划不合法：{err}"
                break
            # 重试次数与条件以第一次提交的计划为准，重算出的计划不能放宽
            plan, stop = replace(new_plan, retry=retry), new_stop
        self._start_freeze()               # 动作结束、游戏重新冻结：下一次冻结从这里算起
        return ActOutcome(result, obs, image, total_game_s, total_auto, notes, attempts)

    def _stop_list(self, stop_on: list[str] | None, forced: list[str] = ()) -> list[str]:
        stop = list(stop_on) if stop_on else list(DEFAULT_STOP_ON)
        bad = [s for s in stop if s not in VALID_STOP_ON]
        if bad:
            raise ActError(f"未知的截断条件 {bad}；可用：{sorted(VALID_STOP_ON)}")
        # Completed remains true throughout the heart prompt and results. Once
        # reported, it must not truncate every subsequent agent confirmation.
        obs = self.last_obs or {}
        map_settlement = getattr(self, 'map_task', None) and (obs.get('level') or {}).get('completed')
        ending = ((self.cfg.cutscene_mode == 'agent' and self._pending_complete) or self._ending_agent
                  or map_settlement or self._speedrun_retry_ending(obs)
                  or self._detour_completed())
        if ending:
            stop = [item for item in stop if item != 'complete']
        for must in ("death", *(("complete",) if not ending else ()), *forced):
            if must not in stop:
                stop.append(must)
        return stop

    def _allowed_letters(self) -> set[str]:
        """这次 act 可用的按键：速通模式（开放全部游戏操作）、智能体自理模式、片尾交给智能体时，以及开了计划外地图
        （要自己用 P、B 操作暂停菜单与选章界面）时开放桥接的全部按键；其余 主控托管模式只开放游玩按键与 C。"""
        if (getattr(self.cfg, 'full_control', False)
                or self.cfg.cutscene_mode == 'agent' or self._ending_agent or self._detour_agent
                or self._speedrun_menu_allowed() or self._speedrun_retry_ending(self.last_obs or {})
                or detour_enabled(self.cfg) or self._in_detour()):   # 开关关掉时还在计划外地图里：照样能离开
            return LETTERS
        return AGENT_LETTERS

    def _requires_single_run(self) -> bool:
        piece = getattr(self, 'piece', None)
        return (not is_explore(self.cfg) and getattr(self.cfg, 'play_scope', 'chapter') not in ('visited', 'map_task')
                and not (getattr(self.cfg, 'speedrun_summit_epilogue', False) and piece == Piece(8))
                and (piece is None or piece.whole()))

    def _speedrun_menu_allowed(self) -> bool:
        from .action_policy import permissions_for
        if not self._requires_single_run():
            return False
        permissions = permissions_for(self.cfg)
        return permissions.restart_chapter or permissions.return_to_map

    def _invalid_speedrun_time(self, obs=None) -> bool:
        if not self._requires_single_run():
            return False
        source = self._summit_source(obs or {}) or (obs or {}).get('level') or (obs or {}).get('completion') or {}
        return source.get('chapterTimeValid', getattr(self.metrics.state, 'chapter_time_valid', None)) is False

    def _speedrun_retry_ending(self, obs) -> bool:
        if obs.get('saveQuitPending'):
            return False      # 保存并退出、还没从存档继续：这一趟没有结束（桥接 1.28.0）
        if not ((obs.get('level') or {}).get('completed') or obs.get('scene') in END_SCENES
                or (obs.get('scene') == 'Level' and self._summit_source(obs))):
            return False
        if self._invalid_speedrun_time(obs):
            return True
        if (getattr(self, 'speedrun_target_ticks', None) is None or self._in_detour()
                or self._pending_complete or self._ending_pending or self._ending_agent or self.done):
            return False
        return self._qualified_speedrun_ticks(self._timed_finish(obs) or {}) is None

    def _timed_finish(self, obs):
        """Only the native finishing scene can attest an exact time for this map."""
        scene = obs.get('scene')
        native = self._summit_source(obs)
        source = native or (obs.get('completion') if scene == 'AreaComplete' else obs.get('level') if scene == 'Level' else None)
        if (not source or (not native and scene == 'Level' and source.get('completed') is not True)
                or self.piece is None or (source.get('sid'), source.get('side')) !=
                (CHAPTER_SIDS.get(self.piece.chapter), self.piece.side)
                or (obs.get('save') or {}).get('slot') != self.cfg.save_slot):
            return None
        ticks = source.get('chapterTimeTicks')
        result = {'map': source['sid'], 'side': source['side'], 'slot': self.cfg.save_slot,
                  'ticks': ticks if type(ticks) is int and ticks >= 0 else None,
                  'valid': source.get('chapterTimeValid') is True}
        if self.cfg.speedrun_record_on_demand:
            result['recorded_from_start'] = bool(
                source.get('chapterRecordedFromStart') is True and self.verify_speedrun_capture
                and self.verify_speedrun_capture())
        return result

    def _qualified_speedrun_ticks(self, attempt=None):
        if attempt is None:
            attempt = self.metrics.state.speedrun_last_attempt or {}
        ticks = attempt.get('ticks')
        if self.cfg.speedrun_record_on_demand and attempt.get('recorded_from_start') is not True:
            return None
        if (attempt.get('valid') is True and type(ticks) is int and 0 <= ticks < self.speedrun_target_ticks
                and self.piece is not None and (attempt.get('map'), attempt.get('side'), attempt.get('slot')) ==
                (CHAPTER_SIDS.get(self.piece.chapter), self.piece.side, self.cfg.save_slot)):
            return ticks
        return None

    def _speedrun_retry_note(self, obs) -> str:
        if self._invalid_speedrun_time(obs):
            prefix = '本次为灰计时练习，未登记整章速通成绩。'
        else:
            from .speedrun_goal import target_seconds_text
            attempt = self._timed_finish(obs) or self.metrics.state.speedrun_last_attempt or {}
            ticks = attempt.get('ticks')
            target = target_seconds_text(self.speedrun_target_ticks)
            prefix = (f'本次有效通关用时 {target_seconds_text(ticks)} 秒，未达到严格低于 {target} 秒的目标。'
                      if attempt.get('valid') is True and type(ticks) is int and ticks >= self.speedrun_target_ticks
                      else f'整章速通目标仍待达成：有效通关须严格低于 {target} 秒。')
            if self.cfg.speedrun_record_on_demand and not attempt.get('recorded_from_start'):
                prefix = ('本次没有可核实的章首连续录像。' if self.speedrun_recording
                          else '本次为未录制练习。回到选章后，准备好输入时调用开启录像工具。')
        if self._summit_source(obs):
            return prefix + '山顶片尾已原生进入尾声。用暂停菜单返回选章，再从山顶章节开头重试。'
        return prefix + '请按当前界面确认结算，在选章界面从章节开头再试。'

    def _least_frames(self, plan: PlanSpec, planned: int) -> int:
        """这次 act 最少要推进的帧数。只管正常游玩：角色不可操作时（菜单、结算、对白等剧情输入）不限制；
        TAS 文件按游标分段时，文件的最后一段剩多少就放多少（不能补帧，补了会和输入来源对不上）。"""
        if (self.last_obs or {}).get('scene') != 'Level' or not self._agent_controls(self.last_obs or {}):
            return 1
        source = plan.input_source
        if source is not None and source['offset'] + planned >= source['total']:
            return 1
        return act_frame_min(self.cfg)

    def _pad_retry_plan(self, plan: PlanSpec) -> PlanSpec:
        """自动重试重算出的计划不足最短帧数时，在末尾补空帧（死亡、换房等截断条件照样提前停下），免得重试链因此中断。"""
        if plan.input_format != 'celeste_ai' or plan.input_source is not None:
            return plan
        try:
            allowed = self._allowed_letters()
            planned = len(expand_inputs(plan.inputs, act_frame_cap(self.cfg), allowed))
        except ActError:
            return plan                      # 不合法的计划交给 _check_plan 报错
        least = self._least_frames(plan, planned)
        return replace(plan, inputs=list(plan.inputs) + [str(least - planned)]) if planned < least else plan

    def _check_plan(self, plan: PlanSpec) -> list[str]:
        if plan.input_format == 'celeste_tas':
            if self.cfg.cutscene_mode != 'agent':raise ActError('TAS输入须使用智能体自理模式，避免主控额外输入改变时序')
            try:frames = tas.expand(plan.inputs, act_frame_cap(self.cfg))
            except ValueError as exc:raise ActError(str(exc)) from exc
            with self.lock:
                if self._input_formats is None:self._input_formats = self.client.call('hello').get('input_formats', ['celeste_ai'])
            if 'celeste_tas' not in self._input_formats:raise ActError('TAS输入需要桥接1.0.20或更新版本')
        else:
            allowed = self._allowed_letters()
            frames = expand_inputs(plan.inputs, act_frame_cap(self.cfg), allowed)
            if any(token.startswith('A:') and token.count(':') == 2 for frame in frames for token in frame.split(',')):
                with self.lock:
                    if self._raw_stick is None:self._raw_stick = bool(self.client.call('hello').get('raw_stick'))
                if not self._raw_stick:raise ActError('摇杆原值 A:x:y 需要桥接 1.26.0 或更新版本')
        least = self._least_frames(plan, len(frames))
        if len(frames) < least:
            raise ActError(f"一次至少推进 {least} 帧（这次只有 {len(frames)} 帧）：请在末尾补上空帧或继续保持按键；"
                           "死亡、换房等截断条件照样会提前停下")
        if plan.input_source is not None and (len(plan.input_source['locations']) != len(frames) or plan.input_source['offset'] + len(frames) > plan.input_source['total']):
            raise ActError('input_source与本次实际计划帧数不一致')
        if plan.expect is not None and len(plan.expect) > len(frames):
            raise ActError(f'"expect" 有 {len(plan.expect)} 帧，比按键的 {len(frames)} 帧还多')
        return frames

    def _execute(self, plan: PlanSpec, frames: list[str], thought: str, stop: list[str], plan_file: str | None,
                 attempt: int, stiff_stats: dict | None = None, *, plan_transitions: bool = False):
        """执行一次计划：推进游戏、自动推进非可控段、记录日志与工作区数据。"""
        if attempt == 0 and self.playback is not None:
            # 规划回放（游戏不推进）：先等排队的轮次放完（不持有连接锁，回放线程要用），再把镜头送回 Madeline
            self.playback.drain()
            if (ticket := REQUEST_TICKET.get()) is not None and (reason := ticket.refused()):
                raise ActError(reason)   # The request ended while planning playback was draining.
            self._before_advance()
            with self.lock:
                self.playback.final()
        self.metrics.set_thought(thought, formal=attempt == 0)   # 正式思考不带"（自动重试 N）"的后缀
        try:  # 这段动作的思考在推进之前就进 HUD 的公开解说历史（动作结束后 decisions.jsonl 用同一个 id）
            publish(self.run_dir, f"act:{self.decision_index}:{attempt}", thought,
                    kind="正式思考" if getattr(self.cfg, "formal_thought", False) else "尝试")
        except OSError:
            pass
        self.metrics.update(status="executing")
        extra = {"expect": plan.expect, "tolerance": plan.tolerance} if plan.expect else {}
        if plan.input_format != 'celeste_ai':extra['input_format'] = plan.input_format
        self._before_advance()
        # HUD 每 0.1 秒取一次数据、淡入 0.2 秒：等它换上这段动作的思考语句再推进，
        # 录像里新语句就和这段动作的第一帧同时出现（游戏冻结时录像不写帧，这段等待不进录像）
        time.sleep(self.cfg.thought_lead_s)
        with self.lock:
            if self.goals.stop_motion.is_set():
                raise ActError("已请求停止，本次动作未执行")
            # 操控 PlayerSeeker 时 Madeline 被它碰到会"死亡"（游戏不计入死亡统计）：这次动作里的 death 不计数
            self._seeker_act, self._seeker_death = seeker_control(self.last_obs or {}), False
            resumed = self._resume_auto_handling() if attempt == 0 else []
            stiff = self._stiffen(stiff_stats) if attempt == 0 else {}
            if stiff.get("note"):
                resumed = [*resumed, stiff["note"]]
            skipped = bool(stiff.get("interrupted"))
            if skipped:
                # 僵直期间死亡、换房或通关：这次的按键不执行，把僵直这一段的结果交给智能体（事件已在僵直时处理）
                game_s, obs, image = 0.0, stiff["obs"], stiff["image"]
                # consumed 是你的按键执行了几帧（0）；trajectory 与 events 是僵直这一段的
                result = {**stiff["result"], "consumed": 0, "planned": len(frames), "deviation": None,
                          "stiffness_interrupted": True}
            else:
                t0 = time.monotonic()
                reply = self.client.call("step", inputs=plan.inputs, stop_on=stop, speed=self._advance_speed(self.cfg.play_speed), image=True,
                                         scope="room", fields=True, entityTrajectory=True, progress=PROGRESS_EVERY,
                                         on_event=self._on_progress, **self._stop_rooms(), **extra)
                game_s = time.monotonic() - t0
                result, obs, image = reply["result"], enrich_obs(reply["obs"]), reply.get("image")
            if self.token_menu is not None and self.token_menu.state is not None and result.get('stop') == 'controllable':
                resumed.append('暂停或重试的恢复边界已到，原计划剩余输入未执行；先结算暂停累计的 Token 推进，再根据新观测重新规划。')
            if stiff.get("info"):
                result["stiffness"] = stiff["info"]
            result['input_format'] = stiff["info"]["input_format"] if skipped else plan.input_format
            if plan.input_format == 'celeste_tas' or plan.input_source is not None:   # TAS 文件转成 celeste_ai 的窗口同样给游标
                used = result['consumed']
                source = plan.input_source or {}
                offset = source.get('offset', 0)
                result['input_cursor'] = {'source':source.get('path'), 'sha256':source.get('sha256'),
                                          'start':offset, 'next':offset + used, 'total':source.get('total',len(frames)),
                                          'source_lines':[source.get('start_line'),source.get('end_line')]}
                locations = source.get('locations') or []
                if used < len(locations):result['input_cursor']['next_location'] = locations[used]
                elif source.get('following_location'):result['input_cursor']['next_location'] = source['following_location']
                result['remaining_inputs'] = tas.compress(frames[used:])
            if (result.get('stop') in {'recording_boundary', 'native_transition', 'map_task_boundary'} or result.get('token_boundary_limited')) and 'input_cursor' not in result:
                result['remaining_inputs']=tas.compress(frames[result.get('consumed',0):])
            if self.sim_energy and not skipped:
                from .sim_assist import moving_frames
                previous = (self.last_obs or {}).get("player") or {}
                self.sim_energy.reward(moving_frames=moving_frames(result.get("trajectory") or [], previous.get("pos")))
            if not skipped:
                self._log_frames(result, frames, thought, auto=False, input_format=plan.input_format)
                self._note_map(obs)            # 先认清这一步停在哪张地图：计划外地图的通关、死亡与房间不算进计划
                self._handle_events(result, obs)
                self._commit_completion(obs)
                self._note_obs_room(obs)
            self._seeker_act = False
            if not idle_uncontrolled(obs):
                self._idle_handover = False     # 已离开"不可操作又不在剧情里"的状态：以后照常自动推进
            self.goals.check(self.goal_values(obs))
            self.metrics.add(play_game_s=game_s, frames_played=result["consumed"],
                             decisions=1 if attempt == 0 else 0)

            auto_frames, notes = 0, list(resumed)
            if result.get('map_task_fault'):
                notes.append(result['map_task_fault'])
            if result['stop'] == 'native_transition' and summit_epilogue_source(obs):
                notes.append('游戏已从山顶片尾原生衔接尾声，剩余输入没有执行。')
                if not self.done and (self._invalid_speedrun_time(obs) or
                                      self.speedrun_target_ticks is not None and self._qualified_speedrun_ticks() is None):
                    notes.append(self._speedrun_retry_note(obs))
            transition = self._transition_for(obs)
            token_respawning = self.token_death_recovering(obs)
            respawn_handover = token_respawning or (self.cfg.cutscene_mode == 'agent' and
                               (transition is not None and transition.kind == 'respawn'
                                or (obs.get('player') or {}).get('dead')))
            if token_respawning:
                notes.append('已死亡并清空按键。后续 Token 会用空输入推进重生；你仍可按画面明确操作。')
            elif respawn_handover:
                notes.append('已出现死亡或房间重试后的重生状态，本次动作后未自动等待。'
                             + ('TAS 格式继续用显式 TAS 输入或空帧推进，observe 不自动等待。'
                                if plan.input_format == 'celeste_tas' else
                             '普通死亡可用 act 显式发送 C 确认以缩短部分动画；也可选择 observe 或 cutscene(watch) 有界等待。'
                             '确认键由你按画面决定，主控不代按；单次未恢复不足以判定阻塞。'))
            if self._seeker_death:
                notes.append(SEEKER_DEATH_NOTE)
            ending_agent = self._ending_agent       # 片尾已交给智能体：主控不再自动推进
            # 计划外地图的片尾交给了智能体，或智能体自己打开了暂停菜单（auto 模式开了计划外地图）：同样不自动推进
            handed = ending_agent or self._detour_agent or self._agent_menu(obs)
            if plan_transitions and room_transition_pending(obs):
                handed = True
                notes.append('换房转场还没走完，本次按键已用完。按 transition_input="plan" 的约定，主控没有按住出房那一帧的键代为推进；'
                             '请继续用 act 提供转场剩余帧的按键。')
            elif plan_transitions and idle_uncontrolled(obs):
                # 换房后的入场、落地动画（IntroJump 等）这类"不可操作又不在剧情里"的状态：计划自己决定这几帧怎么走
                # （例如在落地动画里按暂停），主控不代为推进到可操作。
                handed = True
                notes.append('Madeline 还不能操作（例如换房后的入场或落地动画），本次按键已用完。按 transition_input="plan" 的约定，'
                             '主控没有代为推进到可操作；这几帧可以按暂停，也可以继续用 act 提供空帧走完。')
            if not handed and not respawn_handover and not result.get('map_task_fault') and result['stop'] not in BLOCK_STOPS | {'native_transition', 'map_task_boundary'} and plan.input_format != 'celeste_tas' and not self.done and (self.cfg.cutscene_mode == 'agent' or not self.chapter_finished) and not self.goals.stop_motion.is_set() and (not self._agent_controls(obs)
                    or story_pending(obs)):
                obs, image, auto_frames, more = self._auto_advance(obs, image)
                notes.extend(more)        # 接在执行前的说明（续推剧情、思考僵直）后面，不覆盖它们
                if self.cfg.cutscene_mode == 'agent':
                    self._commit_completion(obs)
            if self._ending_pending and not self.done and not self.goals.stop_motion.is_set():
                obs, image, more = self._finish_ending()
                notes.extend(more)
            elif ending_agent and not self.done and self._at_chapter_select(obs):
                self.end_scene, self._ending_agent = obs.get('scene'), False
                self._mark_done("章节完成")
                notes.append("已回到选章地图，主控确认本章完成")
            if self._detour_ending and not self.done and not self.goals.stop_motion.is_set():
                obs, image, more = self._finish_detour()
                notes.extend(more)
            elif self._detour_agent and self._at_chapter_menu(obs):
                self._detour_agent = False      # 智能体自己走完了计划外地图的片尾：之后照常自动推进
            if self.chapter_finished and not self.done and not self.goals.stop_motion.is_set():
                obs, image, more = self._enter_next_chapter(obs)
                notes.extend(more)
            self.goals.check(self.goal_values(obs))
            self._write_sim_state()
            self._note_map(obs)
            notes.extend(self._take_detour_notes())

            if result.get('block'):
                from .action_policy import block_note
                notes.append(block_note(result['block'], detour=detour_enabled(self.cfg)))
            if (note := self._completion_panel_note(obs)) and note not in notes:
                notes.append(note)

        self.metrics.update(last_stop=result["stop"])
        obs = self._track_motion(obs)
        self._update_metrics_from_obs(obs)
        self._write_workspace(obs, {
            "decision": self.decision_index, "attempt": attempt, "thought": thought, "inputs": plan.inputs,
            "plan_file": plan_file, "stop_on": stop, "tolerance": plan.tolerance if plan.expect else None,
            "input_format":plan.input_format, "input_source":plan.input_source,
            "result": result, "auto_frames": auto_frames, "auto_notes": notes,
        })
        self._decisions_log.write(json.dumps({
            "i": self.decision_index, "attempt": attempt, "t": round(self.metrics.elapsed(), 3),
            "effort": self.metrics.state.effort, "thought": thought,
            "fast_requested": self.metrics.state.turn_fast_requested,
            "service_tier_requested": self.metrics.state.turn_service_tier_requested,
            "decision_wait_s": round(self.metrics.state.decision_wait_s, 3) if attempt == 0 else None,
            "inputs": plan.inputs, "plan_file": plan_file, "stop_on": stop, "stop": result["stop"],
            "input_format":plan.input_format, "input_cursor":result.get('input_cursor'),
            "stiffness": result.get("stiffness"),
            "consumed": result["consumed"], "planned": result["planned"], "events": result["events"],
            "deviation": result.get("deviation"), "game_s": round(game_s, 3),
            "auto_frames": auto_frames, "auto_notes": notes,
        }, ensure_ascii=False) + "\n")
        self._decisions_log.flush()
        return result, obs, image, game_s, auto_frames, notes

    # ---- 非可控段：按剧情模式交接，自动处理转场、死亡与重生 ----

    def _transition_epoch(self):
        return getattr(self, 'game_process_id', None), getattr(self, 'reload_epoch', 0)

    @staticmethod
    def _transition_identity(obs, level):
        return ((obs.get('save') or {}).get('slot'), level.get('sid'), level.get('side') or 'A', level.get('room'))

    def _ingest_transition(self, obs, result=None):
        """Accept observed death evidence once, including eventless pause-menu retries."""
        frame = obs.get('frame')
        if type(frame) is not int:
            return
        level = obs.get('level') or {}
        identity, epoch = self._transition_identity(obs, level), self._transition_epoch()
        previous = getattr(self, '_transition_observed', None)
        if previous is None and self.last_obs:
            before = self.last_obs
            previous = (epoch, before.get('scene'), self._transition_identity(before, before.get('level') or {}),
                        before.get('frame'), (before.get('level') or {}).get('deaths'))
        deaths = level.get('deaths')
        self._transition_observed = (epoch, obs.get('scene'), identity, frame, deaths)
        if (self.cfg.cutscene_mode != 'agent' or obs.get('scene') != 'Level' or not identity[1]
                or identity[3] is None or (self.cfg.save_slot is not None and identity[0] != self.cfg.save_slot)
                or seeker_control(obs) or getattr(self, '_seeker_act', False)):
            return
        events = [e for e in (result or {}).get('events', []) if e.get('type') == 'death'
                  and type(e.get('frame')) is int and e['frame'] <= frame
                  and e.get('detail', identity[3]) == identity[3]]
        increased = (previous is not None and previous[:3] == (epoch, 'Level', identity)
                     and type(previous[3]) is int and frame > previous[3]
                     and type(previous[4]) is int and previous[4] >= 0
                     and type(deaths) is int and deaths > previous[4])
        start = max(e['frame'] for e in events) if events else frame if increased else None
        if start is None:
            return
        current = getattr(self, '_transition_wait', None)
        if (not current or current.kind != 'respawn' or current.identity != identity or current.epoch != epoch
                or start > current.start_frame and (increased or not previous
                                                    or type(previous[3]) is int and start > previous[3])):
            self._transition_wait = TransitionWait('respawn', identity, epoch, start,
                                                   evidence='death_event' if events else 'death_counter')

    def _save_transition_wait(self, obs):
        self._transition_for(obs)
        current = getattr(self, '_transition_wait', None)
        value = {'wait': None}
        if current:
            value = {'wait': {'kind': current.kind, 'identity': list(current.identity), 'epoch': list(current.epoch),
                             'start_frame': current.start_frame, 'stalled_at': current.stalled_at,
                             'evidence': current.evidence},
                     'frame': obs.get('frame'), 'deaths': (obs.get('level') or {}).get('deaths')}
        self._persist_transition_wait(value)

    def _persist_transition_wait(self, value, *, required=False):
        if value != getattr(self, '_transition_saved', None):
            try:
                write_json(self.run_dir / 'transition_wait.json', value)
                self._transition_saved = value
            except OSError as exc:
                if required:
                    raise
                print(f'[run] 过渡恢复状态未写入：{exc}', flush=True)

    def _restore_transition_wait(self, obs):
        previous = self.metrics.state.resumed_from
        if (not previous or type(getattr(self, 'game_process_id', None)) is not int
                or self.cfg.cutscene_mode != 'agent' or getattr(self, 'reload_observation_required', False)):
            return
        try:
            saved = load_json(Path(previous) / 'transition_wait.json')
            wait = saved.get('wait') or {}
            frame, start, stalled = obs.get('frame'), wait.get('start_frame'), wait.get('stalled_at')
            epoch = wait.get('epoch')
            level = ((obs.get('reload_boundary') or {}).get('session') or {}
                     if wait.get('kind') == 'entry' and obs.get('scene') in {'LevelEnter', 'LevelLoader', 'IntroVignette'}
                     else obs.get('level') or {})
            if (wait.get('kind') not in {'entry', 'respawn'} or type(start) is not int or type(frame) is not int
                    or not 0 <= start <= frame or saved.get('frame') != frame
                    or not isinstance(epoch, list) or len(epoch) != 2 or epoch[0] != self.game_process_id
                    or type(epoch[1]) is not int or epoch[1] < 0
                    or getattr(self, 'reload_epoch', 0) not in (0, epoch[1])
                    or wait.get('identity') != list(self._transition_identity(obs, level))
                    or saved.get('deaths') != (obs.get('level') or {}).get('deaths')
                    or stalled is not None and (type(stalled) is not int or not start <= stalled <= frame)):
                return
            # Carry the previous controller's local reload generation forward;
            # never rewrite old evidence to fit a new game process or rebuilt room.
            self.reload_epoch = epoch[1]
            self._transition_wait = TransitionWait(wait['kind'], tuple(wait['identity']), self._transition_epoch(),
                                                   start, stalled, wait.get('evidence'))
            self._transition_for(obs)
        except (OSError, ValueError, TypeError, AttributeError):
            return  # Old runs have no transition record; missing players alone are not death evidence.

    def _transition_for(self, obs, *, remember=True):
        """Identify an already authorized, input-free transition on a bridge frame."""
        if remember:
            self._ingest_transition(obs)
        if self.cfg.cutscene_mode != 'agent' or type(frame := obs.get('frame')) is not int:
            return None
        current = getattr(self, '_transition_wait', None)
        epoch = self._transition_epoch()
        level, player = obs.get('level') or {}, obs.get('player') or {}
        scene = obs.get('scene')
        if scene == 'LevelEnter' or (scene in {'LevelLoader', 'IntroVignette'} and current and current.kind == 'entry'):
            entered = (obs.get('reload_boundary') or {}).get('session') or {}
            identity = self._transition_identity(obs, entered)
            target = self.navigation.target
            if (target is not None and self.cfg.save_slot is not None and identity[0] == self.cfg.save_slot
                    and identity[1:3] == (CHAPTER_SIDS.get(target.chapter), target.side)):
                if (not current or current.kind != 'entry' or current.identity != identity
                        or current.epoch != epoch or frame < current.start_frame):
                    current = TransitionWait('entry', identity, epoch, frame) if remember and scene == 'LevelEnter' else None
            else:
                current = None
        elif (scene != 'Level' or not current or current.kind != 'respawn'
              or current.identity != self._transition_identity(obs, level) or current.epoch != epoch
              or frame < current.start_frame or obs.get('controllable')
              or not (obs.get('player') is None or player.get('dead') or player.get('state') == 'IntroRespawn' or level.get('screenWipe'))):
            current = None
        if remember:
            self._transition_wait = current
        if (obs.get('input_format') == 'celeste_tas' or obs.get('controllable') or story_input(obs)
                or story_decision(obs) or obs.get('pauseMenu') or level.get('paused')):
            return None
        return current

    @staticmethod
    def _settled(obs: dict) -> bool:
        """主控托管模式下可以把按键交给智能体了：角色可操作，而且剧情（含正在跳过的剧情）已经结束。
        有的剧情在跳过的淡出过程中角色已报告可操作（例如 5A 开场），这时还要接着推进到剧情结束。"""
        level = obs.get('level') or {}
        return bool(obs.get('controllable')) and not (level.get('inCutscene') or level.get('skippingCutscene'))

    def _handed_over(self, obs: dict) -> bool:
        """Madeline 不可操作，但按键照样交给智能体、主控不自动推进：在操控 PlayerSeeker；或不可操作又不在剧情里、
        主控已等满 IDLE_GIVE_UP_FRAMES 交回（状态没变）。"""
        return seeker_control(obs) or (self._idle_handover and idle_uncontrolled(obs))

    def _agent_controls(self, obs: dict) -> bool:
        """按键由智能体操作：Madeline 可操作，或 _handed_over。"""
        return not (obs.get('level') or {}).get('skippingCutscene') and (
            bool(obs.get('controllable') or obs.get('mapPanel')) or self._at_chapter_menu(obs) or self._handed_over(obs))

    def _resume_auto_handling(self) -> list[str]:
        """（调用方持有连接锁）自动跳过剧情时，上一次的自动推进可能被用户暂停打断，游戏停在转场、剧情或对白中途：
        先接着自动推进到可操作，再执行智能体的按键，不把按键落在剧情上。推进后仍不可操作（又被暂停）就不执行这次动作。"""
        last = self.last_obs or {}
        if (self.cfg.cutscene_mode != 'auto' or self._ending_agent or not last or self._settled(last)
                or self._handed_over(last) or self._detour_agent or self._agent_menu(last)
                or last.get('pauseHint') or self.token_death_recovering(last) or self._speedrun_retry_ending(last)):
            return []
        obs = enrich_obs(self.client.call("observe", image=False, entities=False, tiles=False)["obs"])
        if (obs.get('scene') != 'Level' or self._settled(obs) or self._handed_over(obs)
                or obs.get('pauseHint') or self._agent_menu(obs) or self._speedrun_retry_ending(obs)):
            return []
        obs, _, _, notes = self._auto_advance(obs, None)
        self.last_obs = obs
        if self._ending_pending and not self.done:
            self.last_obs, _, more = self._finish_ending()
            notes = [*notes, *more]
            raise ActError('执行前主控接着推进了上次被打断的转场或剧情，章节已通关：' + '；'.join(map(str, notes))
                           + ('。这次动作没有执行，请结束本轮。' if self.done else '。这次动作没有执行，请先 observe 再按上面的说明处理片尾。'))
        if self._detour_ending and not self.done:
            self.last_obs, _, more = self._finish_detour()
            notes = [*notes, *more, *self._take_detour_notes()]
            raise ActError('执行前主控接着推进了上次被打断的转场或剧情，计划外地图已通关：' + '；'.join(map(str, notes))
                           + '。这次动作没有执行，请先 observe 再操作。')
        if self.done:
            raise ActError(f"本次试玩已结束（{self.done_reason}），请结束本轮。")
        if self.chapter_finished:
            if not self.goals.stop_motion.is_set():
                self.last_obs, _, more = self._enter_next_chapter()
                notes = [*notes, *more]
            raise ActError('执行前主控接着推进了上次被打断的转场或剧情，章节已通关：' + '；'.join(map(str, notes))
                           + '。这次动作没有执行，请先 observe 再操作。')
        if (obs.get('level') or {}).get('skippingCutscene'):
            raise ActError('剧情仍在跳过，这次动作没有执行。' + '；'.join(map(str, notes)))
        if not obs.get('controllable'):
            if self._handed_over(obs):
                # PlayerSeeker，或不可操作又不在剧情里、主控已等满时限交回：照常执行智能体的按键
                return ['执行前主控接着自动推进，角色仍不可操作但不在剧情里，按你的输入执行', *notes]
            if awaiting_confirm(obs):
                # 画面冻结在等确认、主控按确认也没用：照常执行智能体的按键（它可以发 C 确认），不再拒绝
                return ['执行前主控接着自动推进，画面仍冻结在等确认，按你的输入执行', *notes]
            raise ActError('游戏还在转场或剧情中，主控的自动推进被打断（' + '；'.join(map(str, notes)) + '），这次动作没有执行；稍后再试')
        return ['执行前，主控先接着自动推进了上次被打断的转场或剧情', *notes]

    def _auto_advance(self, obs: dict, image: str | None, *, stop_for_skip: bool = True, story_mode: str | None = None,
                      wait_budget: int = AGENT_STORY_WAIT_FRAMES):
        if not getattr(self.cfg, 'token_drift', False):
            return self._auto_advance_steps(obs, image, stop_for_skip=stop_for_skip,
                                            story_mode=story_mode, wait_budget=wait_budget)
        started = time.monotonic()
        before = self.metrics.state.auto_game_s
        try:
            return self._auto_advance_steps(obs, image, stop_for_skip=stop_for_skip,
                                            story_mode=story_mode, wait_budget=wait_budget)
        except TokenMenuBoundary:
            self.metrics.add(auto_game_s=max(0, time.monotonic()-started-(self.metrics.state.auto_game_s-before)))
            raise

    def _auto_advance_steps(self, obs: dict, image: str | None, *, stop_for_skip: bool = True,
                            story_mode: str | None = None, wait_budget: int = AGENT_STORY_WAIT_FRAMES):
        """非可控段一律按正常速度推进（与原版一致，录像里不快进）。
        auto模式跳过剧情；agent模式在决策机会、实际输入节点或恢复控制时交回。
        显式 watch/advance/choose 后忽略本段的跳过机会，播至下一实际输入节点。"""
        mode = story_mode or self.cfg.cutscene_mode
        map_task = getattr(self, 'map_task', None)
        map_boundary = False
        self._note_first_goal_entry(obs)
        total, notes = 0, []
        history = []

        def remember(observation):
            for item in observation.get('story') or []:
                if item.get('kind') == 'mini_dialogue':
                    continue
                text = item.get('text', '')
                if not text:
                    continue
                entry = {k: item[k] for k in ('kind', 'text', 'speakerPortrait') if k in item}
                if (history and history[-1].get('kind') == entry.get('kind')
                        and history[-1].get('speakerPortrait') == entry.get('speakerPortrait')):
                    previous = history[-1]['text']
                    if previous.startswith(text):
                        continue
                    if text.startswith(previous):
                        history[-1] = entry
                        continue
                if not history or entry != history[-1]:
                    history.append(entry)
        skip_tries = 0  # 本段剧情已尝试跳过的次数
        pause_waited = 0  # 剧情里游戏暂时不让暂停（淡入淡出、转场）时已等的帧数
        menu_closes = 0  # 自动跳过剧情时关掉残留暂停菜单的次数
        frozen_frames, confirms = 0, 0  # 连续停在"画面冻结等确认"的帧数、主控按确认的次数
        idle_frames = 0  # 连续"不可操作又不在剧情里"（idle_uncontrolled）的帧数
        map_wait = 0  # auto 模式回地图途中（map_transition）空帧等待的帧数
        self.metrics.update(status="auto")
        self._before_advance()
        t0 = time.monotonic()

        def log_step(inputs: list[str], result: dict, observation=None) -> None:
            nonlocal total, map_boundary
            total += result["consumed"] + result.get("loadingFrames", 0)
            self.metrics.add(frames_auto=result["consumed"])
            self._log_frames(result, expand_inputs(inputs, 10_000, LETTERS), "(自动推进)", auto=True)
            self._handle_events(result, observation)
            map_boundary = map_boundary or bool(map_task and (result.get('stop') == 'map_task_boundary'
                                                             or result.get('map_task_fault')))

        for _ in range(600):
            if map_boundary:
                break
            if self._summit_source(obs):
                self._commit_completion(obs)
            if self.done or obs.get('mapPanel') or (mode != 'agent' and self.chapter_finished) or self.goals.stop_motion.is_set():
                break
            guard = getattr(self, 'control_guard', None)
            if guard and guard():
                notes.append('用户已暂停，主控停止自动播放。')
                break
            scene = obs.get('scene')
            level = obs.get('level') or {}
            skipping = scene == 'Level' and level.get('skippingCutscene')
            paused = pause_blocks_story(obs)
            pause_hint = bool(obs.get('pauseHint'))
            explicit_story = mode == 'agent' or pause_hint
            # A retry leaves settlement input to the player. A native skip
            # already in progress still needs neutral frames to reach it.
            if (not skipping or paused) and self._speedrun_retry_ending(obs):
                notes.append(self._speedrun_retry_note(obs))
                break
            if paused:
                if mode == 'auto' and menu_closes < 3 and not self._agent_menu(obs):
                    # 自动跳过剧情时暂停菜单只会是跳过剧情留下的（智能体按不了暂停键）：关掉后接着推进
                    menu_closes += 1
                    reply = self.client.call("step", inputs=["1,B", "20"], stop_on=[], speed=self._advance_speed(self.cfg.auto_speed),
                                             image=False, entities=False, tiles=False)
                    log_step(["1,B", "20"], reply["result"])
                    obs = reply["obs"]
                    continue
                notes.append('游戏暂停菜单已打开，主控停止自动播放。')
                break
            automatic_transition = _automatic_loader_transition(obs)
            remember(obs)
            node = story_input(obs)
            if explicit_story and node:
                notes.append({'dialogue': ('地图提示已显示，读完后用 advance 或 act 确认。' if pause_hint
                                           else '对白已完整显示，请决定 advance 或 skip。'),
                              'choice': '对话选项已就绪，请明确 choose，主控不会代选。',
                              'tutorial': '教学输入已就绪，请阅读提示并用 act 操作；不需要 wait。',
                              'memo': '旧纸页面正在等待输入：用 advance 或 act 发送 C 翻页，也可用 U/D 翻页、B 关闭；主控不代按。',
                              'confirm': '当前剧情画面等待确认，请查看画面后用 advance 或 act 发送 C；主控不会代按。',
                              'breathing': '当前是呼吸小游戏，需用 act 操作跳跃 J、冲刺 X 或向上 U 控制羽毛；watch 不会替你操作。',
                              'postcard': '明信片已显示完毕，请用 advance 确认。'}.get(node,
                              f'当前输入节点 {node} 尚未支持，主控停止等待；请查看观测后明确操作。'))
                break
            if mode == 'agent' and stop_for_skip and not skipping and story_decision(obs) == 'skip':
                notes.append(skip_opportunity_hint(obs))
                break
            self._commit_completion(obs)
            if self.done or (mode != 'agent' and self.chapter_finished):break
            if (map_task and (scene == 'AreaComplete' or level.get('completed'))
                    and not (story_pending(obs) or automatic_transition or skipping)):
                notes.append(self._completion_panel_note(obs))
                break
            if mode == 'agent' and (self._pending_complete or scene in END_SCENES) and not (
                    story_pending(obs) or automatic_transition or skipping):
                notes.append('结尾或结算由你操作：观察当前界面，用 act 发送确认 C、返回 B 或所需的空帧。以主控结算反馈为准。'
                             if self._pending_complete else '当前菜单或转场由你输入操作，按本次目标自行导航；主控不代选。')
                break
            if scene in END_SCENES and not story_pending(obs) and not automatic_transition:
                if self._at_chapter_menu(obs) or self._ending_pending or self._detour_ending:
                    # 回到就绪的选章菜单只是导航，不是完成；最终章刚通关时片尾与结算交给 _finish_ending 收尾，
                    # 计划外地图刚通关时交给 _finish_detour
                    break
                if scene == 'AreaComplete' and self._in_detour():
                    # 计划外地图的结算画面（通关事件没被看到时，例如续跑）：不结束本次试玩，片尾与结算交给 _finish_detour
                    self._chapter_complete()
                    break
                if map_transition(obs):
                    # 不结束整次试玩的返回地图、地图上的菜单切换或加载：auto 模式只推进空帧等它就绪，
                    # 就绪后把菜单交回智能体；不代按菜单，也不因离开关卡结束试玩、清空章节队列
                    if map_wait >= MAP_TRANSITION_WAIT_FRAMES:
                        notes.append(f'回地图途中的转场（{scene}）约 {round(map_wait / 60)} 秒仍未就绪，主控停止等待并交回；'
                                     '本次试玩没有结束，请 observe 查看后再操作。')
                        break
                    reply = self.client.call("step", inputs=["10"], stop_on=["controllable", "complete", "story_input"],
                                             speed=self._advance_speed(self.cfg.auto_speed), image=False, entities=False, tiles=False,
                                             progress=PROGRESS_EVERY, on_event=self._on_progress, **self._stop_rooms())
                    log_step(["10"], reply["result"])
                    map_wait += reply["result"]["consumed"] + reply["result"].get("loadingFrames", 0)
                    obs = reply["obs"]
                    continue
                if scene == 'Overworld':
                    menu = obs.get('menu') or {}
                    notes.append(f'已在地图菜单（{menu.get("current")}），本次试玩没有结束；菜单由你用 act 操作，主控不代选。')
                    break
                # 结算画面却没有记下通关（正常不会出现）：章节确已结束，照旧结束本次试玩
                self._mark_done(f"离开关卡（{scene}）")
                break
            if skipping:
                if node:
                    notes.append('剧情跳过期间出现输入节点，已交回当前观测。')
                    break
                if total >= wait_budget:
                    break
                controllable = obs.get('controllable')
                inputs = [str(min(1 if controllable else 30, wait_budget - total))]
                stops = ['story_input', 'death', 'room', 'menu_prompt']
                if not level.get('completed'):
                    stops.append('complete')
                if not controllable:
                    stops.append('controllable')
                reply = self.client.call('step', inputs=inputs, stop_on=stops, speed=1,
                                         image=False, entities=False, tiles=False,
                                         progress=PROGRESS_EVERY, on_event=self._on_progress, **self._stop_rooms())
                result, obs = reply['result'], reply['obs']
                log_step(inputs, result, obs)
                if result.get('block'):
                    from .action_policy import block_note
                    notes.append(block_note(result['block'], detour=detour_enabled(self.cfg)))
                if (result.get('stop') in BLOCK_STOPS | {'death', 'complete', 'menu_prompt', 'recording_boundary', 'cancelled'}
                        or not (result['consumed'] or result.get('loadingFrames'))):
                    notes.append('剧情跳过等待已中止，已交回当前观测。')
                    break
                continue
            watching_while_controllable = (mode == 'agent' and not stop_for_skip and scene == 'Level'
                                          and obs.get('controllable')
                                          and (obs.get('storyPlaybackState') or {}).get('state') == 'playing')
            if (scene == "Level" and obs.get("controllable")
                    and (mode == 'agent' or not level.get('inCutscene')) and not watching_while_controllable):
                break
            if not map_task and level.get("completed") and not story_pending(obs):
                self._chapter_complete()
                break
            if seeker_control(obs):
                notes.append(SEEKER_NOTE)  # 操控 PlayerSeeker：交给智能体，不等 Madeline 恢复控制
                break
            transition = self._transition_for(obs) if mode == 'agent' else None
            if mode == 'agent' and not transition and awaiting_confirm(obs):
                notes.append('画面冻结、角色不可操作，游戏可能在等确认键（例如拿到磁带后的"B 面已解锁"、吃心后的诗句）：'
                             '请观察后用 act 发送 C 确认；主控不代按。')
                break
            if explicit_story:
                playback = obs.get('storyPlaybackState') or {}
                known_transition = (automatic_transition or scene == 'LevelLoader' or level.get('transitioning')
                                    or (obs.get('player') or {}).get('dead') or transition is not None)
                if transition and not transition.progress(obs['frame'])['remaining_frames']:
                    notes.append('已停止等待入场或重生：本次过渡的累计帧预算已用完，或上一次等待没有推进。请核对当前状态。')
                    break
                if playback.get('state') != 'playing' and not known_transition:
                    if idle_uncontrolled(obs):
                        self._idle_handover = True
                    notes.append('主控未识别到可自动等待的阶段，已交回当前观测。未知界面请先核对画面、剧情输入和角色状态。'
                                 f'播放识别：{playback.get("state", "missing")} / {playback.get("source", "missing")}。')
                    if note := _manual_transition_note(obs):
                        notes.append(note)
                    break
                if total >= wait_budget:
                    notes.append(f'本次已等待 {total} 帧，达到剧情播放等待预算；主控交回当前观测。'
                                 '若仍为已确认的播放阶段，可明确 watch 继续；本次未额外发送确认键。')
                    break
            idle = idle_uncontrolled(obs)
            if not idle:
                idle_frames, self._idle_handover = 0, False
            elif idle_frames >= IDLE_GIVE_UP_FRAMES:
                self._idle_handover = True
                notes.append(f'角色不可操作（状态 {(obs.get("player") or {}).get("state")}）又不在剧情、对白、暂停或转场里，'
                             f'主控已等约 {round(idle_frames / 60)} 秒仍未恢复，为免空耗章节计时停止自动推进：请 observe 查看；'
                             '之后的 act 按键照常执行（主控不再先自动推进）。先检查是否存在已知输入节点或其他可操作对象。')
                break
            pause_wait = False
            if not level.get("inCutscene"):
                skip_tries, pause_waited = 0, 0  # 一段剧情结束，下一段剧情可以重新尝试
            elif mode == 'auto' and not level.get("skippingCutscene") and skip_tries < 3:
                skip_tries += 1
                skipped, obs, used, reason = skip_by_pause_menu(self.client, on_step=log_step)
                if skipped:
                    notes.append("用暂停菜单跳过剧情")
                    pause_waited = 0
                    continue
                if reason == "no_skip":
                    skip_tries = 3  # 菜单里没有"跳过"：这段剧情只能看完，不再反复打开菜单
                    notes.append("这段剧情不能跳过，按正常速度播放")
                elif reason == "no_pause" and not used:
                    # 游戏这一刻不让暂停（剧情开头的淡入淡出、转场等，Level.CanPause 为假），一个键都没按：
                    # 不算一次尝试，推进几帧再看（原来算一次，几次机会耗在淡入里，之后整段剧情按正常速度播完）
                    skip_tries -= 1
                    pause_wait = True
                elif reason != "no_pause":
                    continue
            if node == 'choice':
                notes.append('当前需要明确选择对话选项，主控不会代选。')
                break
            if node == 'breathing':
                notes.append('呼吸小游戏需要明确操作：用 act 的 J、X 或 U 控制羽毛；主控不以空帧代替游玩。')
                break
            waiting = awaiting_confirm(obs)
            if not waiting:
                frozen_frames = 0
            elif frozen_frames >= FROZEN_GIVE_UP_FRAMES:
                notes.append(f'画面冻结约 {round(frozen_frames / 60)} 秒，主控按了 {confirms} 次确认 C 仍未恢复，'
                             '为免空耗章节计时停止自动推进：请 observe 查看，可以用 act 发送按键（含 C 确认）尝试，'
                             '根据新观测判断下一步，确需用户介入时再报告阻塞。')
                break
            if mode == 'auto' and node in {'postcard', 'confirm'}:
                inputs = ["1,C", "29"]
            elif mode == 'auto' and waiting:
                inputs = ["1,C", "29"]       # 磁带、吃心等界面在等确认：照真人的做法按确认继续
                confirms += 1
            else:
                # 等游戏允许暂停时步子小一点（最多等 3 秒），能暂停了就尽早跳过
                short = pause_wait and pause_waited < PAUSE_WAIT_FRAMES
                inputs = (["1,C", "29"] if not explicit_story and level.get("dialogWaiting") and not level.get("paused")
                          else [str(min(1 if watching_while_controllable else 30, wait_budget - total))]
                          if explicit_story else ["10" if short else "30"])
            stops = ["controllable", "story_input"] if explicit_story else ["controllable", "complete", "story_input"]
            if mode == 'agent' and stop_for_skip:
                stops.append('story_decision')
            if watching_while_controllable or (mode == 'auto' and level.get('inCutscene') and obs.get('controllable')):
                stops.remove('controllable')
            if transition:
                before_frame = obs['frame']
                inputs = [str(min(int(inputs[0]), transition.progress(before_frame)['remaining_frames']))]
                stops = ['controllable', 'story_input', 'story_decision', 'death', 'room', 'complete']
            keys, input_format = self._held_input
            player = obs.get('player') or {}
            keep_room_input = (keys and input_format == 'celeste_ai' and scene == 'Level' and level.get('transitioning')
                               and player and not (player.get('dead') or player.get('state') == 'IntroRespawn'
                                                   or transition or self.token_after_death(obs)
                                                   or node or story_pending(obs) or story_decision(obs)))
            if keep_room_input:
                # A transition can lead straight into a cutscene without a
                # controllable edge. Recheck the scene before sending more keys.
                inputs = [f'1,{keys}']
                stops = ['controllable', 'story_input', 'story_decision', 'death', 'complete', 'menu_prompt']
            reply = self.client.call("step", inputs=inputs, stop_on=stops,
                                     speed=1 if transition else self._advance_speed(self.cfg.auto_speed), image=False, entities=False, tiles=False,
                                     progress=PROGRESS_EVERY, on_event=self._on_progress, **self._stop_rooms())
            log_step(inputs, reply["result"], reply['obs'])
            obs = reply["obs"]
            stop = reply['result'].get('stop')
            following = self._transition_for(obs) if mode == 'agent' else None
            if mode == 'agent' and ((following and following.kind == 'respawn' and following is not transition)
                                    or (not transition and (obs.get('player') or {}).get('dead'))
                                    or keep_room_input and stop == 'death'):
                notes.append('自动播放期间发生了新的死亡，本次交回控制；可自行选择确认键或 observe/watch 等待重生。')
                break
            if (keep_room_input or transition) and stop in BLOCK_STOPS:
                if transition:
                    transition.stalled_at = obs.get('frame', before_frame)
                if reply['result'].get('block'):
                    from .action_policy import block_note
                    notes.append(block_note(reply['result']['block'], detour=detour_enabled(self.cfg)))
                break
            if keep_room_input and (stop in {
                    'death', 'room', 'complete', 'menu_prompt', 'recording_boundary', 'cancelled'}
                    or not (reply['result']['consumed'] or reply['result'].get('loadingFrames'))):
                break
            if transition:
                if stop in {'room', 'death', 'complete', 'recording_boundary', 'cancelled'}:
                    break
                if not story_input(obs) and story_decision(obs) == 'skip':
                    notes.append(skip_opportunity_hint(obs))
                    break
                if obs.get('controllable') and not story_input(obs):
                    break
                if type(obs.get('frame')) is not int or obs['frame'] <= before_frame:
                    transition.stalled_at = before_frame
                    notes.append('本次有界等待没有取得更新帧，已交回控制。')
                    break
            if pause_wait:
                pause_waited += reply["result"]["consumed"]
            if waiting:
                frozen_frames += reply["result"]["consumed"]
            if idle:
                idle_frames += reply["result"]["consumed"]
        if map_boundary and not self._map_motion_block():
            self._commit_map_task(obs)
        if (obs.get('level') or {}).get('skippingCutscene') and total >= wait_budget:
            notes.append('剧情跳过达到等待预算，已交回当前观测。')
        if confirms and not awaiting_confirm(obs):
            notes.append(f"画面冻结等确认（如磁带、吃心后的提示），主控按了 {confirms} 次确认 C 继续")
        if map_wait:
            notes.append(f"回地图途中的菜单切换或加载：主控只推进了 {map_wait} 帧空帧等待，没有代按菜单")
        remember(obs)
        self.metrics.add(auto_game_s=time.monotonic() - t0)
        if total:
            notes.append(f"主控自动推进了 {total} 帧（转场、剧情、死亡与重生，均为正常速度）")
            # A final map fact can finish the session during an image-less step.
            # Never return the pre-step picture paired with the destination.
            if map_task or (not self.done and (mode == 'agent' or not self.chapter_finished)):
                reply = self.client.call("observe", image=True, scope="room", fields=True)
                obs, image = enrich_obs(reply["obs"]), reply.get("image")
        if total:
            current = [item.get('text') for item in obs.get('story') or []]
            obs['storyPlayback'] = [item for item in history if item['text'] not in current]
        return obs, image, total, notes

    def _before_advance(self) -> None:
        """推进游戏之前的检查（录制时由 run.py 设成"确认游戏窗口没有最小化"）；出错不影响游玩。"""
        self._require_reload_observation()
        if reason := (getattr(self, '_map_task_scope_fault', None) or getattr(self, '_map_task_sync_fault', None)):
            raise ActError(reason)
        if getattr(self, 'speedrun_recording_uncertain', False):
            raise ActError('开录状态待核验，游戏保持冻结；请正常续跑恢复交接。')
        if self.before_advance is not None:
            from .recording import RecordingHalt
            try:
                self.before_advance()
            except RecordingHalt as exc:
                # 录像录不上又没能另起一段：不推进这些录不上的帧（主控已把试玩暂停）
                log_exception('[run] phase=recording_guard', exc)
                raise ActError(f"录像中断：{exc}。主控已暂停试玩，游戏保持冻结，等用户处理；这次按键没有执行，请结束本轮。") from exc
            except Exception as exc:  # noqa: BLE001
                log_exception('[run] 推进前检查出错（忽略）', exc)

    # ---- 日志与统计 ----

    def _on_progress(self, event: dict) -> None:
        """执行中桥接每隔几帧推送一次进度：更新统计，HUD 据此逐帧显示章节计时、冲刺与房间。"""
        if event.get("event") != "progress":
            return
        self.metrics.update(
            chapter_time_ticks=event.get("chapterTimeTicks", self.metrics.state.chapter_time_ticks),
            room=event.get("room", self.metrics.state.room),
            chapter=event.get("sid", self.metrics.state.chapter),
            dashes=event.get("dashes", 0),
            max_dashes=event.get("maxDashes", 0),
            **self._plan_time_progress(event.get("sid"), event.get("chapterTimeTicks")),
            **self._level_clock_progress(event),
        )
        values = self.goal_values()
        values.update(frame=event.get("frame", values.get("frame")), room=event.get("room", values.get("room")),
                      deaths=event.get("deaths", values.get("deaths")), dead=event.get("dead", False),
                      chapter_time_ticks=event.get('chapterTimeTicks', values.get('chapter_time_ticks')))
        values['game_elapsed'] = values['frame']/60 if values['frame'] is not None else None
        values["map"] = f"{event.get('sid', self.metrics.state.chapter)}:{values['side']}"
        if self._requires_single_run() and event.get('chapterTimeValid') is False:
            values['map_complete'] = False
        self._goal_progress = dict(values)
        # 开过计划外地图时进度事件不带面别：只有上一次完整观测确认的计划章节 A 面会话还在接着走（_plan_time_progress）
        # 才按它推进段与终点；这一步里换了地图或会话时，等推进结束后的完整观测（_note_obs_room）再判断
        if ((not self._classifying() or self._plan_progress_ok)
                and self._note_room(event.get("sid"), event.get("room"), event.get("chapterTimeTicks"))):
            self.client.cancel_pending()      # 这一截在终点检查点结束：立即停下（桥接按 stop_rooms 已经停下时多发一次也无妨）
        self.goals.check(values)
        if self.goals.stop_motion.is_set() and not self.goals.cancel_sent:
            self.goals.cancel_sent = True
            self.client.cancel_pending()

    def _current_goal_progress(self):
        epoch = getattr(self, 'game_process_id', None)
        return self._goal_progress if self._goal_progress.get('game_epoch', epoch) == epoch else {}

    def _note_first_goal_entry(self, obs):
        if not getattr(self, '_entered_level', False) and obs.get('scene') == 'Level' and (obs.get('level') or {}).get('sid'):
            values = self.goal_values(obs)
            self.goals.check(values)
            self._goal_progress = values
            self._entered_level = True

    def goal_values(self, obs=None):
        observation = obs if obs is not None else self.last_obs or {}
        level = observation.get("level") or {}
        sid = level.get("sid", self.metrics.state.chapter)
        side = level.get("side", getattr(self.metrics.state, "chapter_side", "A"))
        complete = bool(level.get("completed")) and not story_pending(observation)
        if self.cfg.cutscene_mode == 'agent':
            complete = self._pending_complete and self._agent_completion_ready(observation)
        # 没有观测（例如续跑刚连上、还没 observe）时帧号未知：给 None，不用 0 冒充真实帧号，
        # 否则游戏时长目标会锚在 0、把新进程启动以来的菜单与加载帧都算进去
        values = {"room": level.get("room", self.metrics.state.room), "map": f"{sid}:{side}", "side": side,
                "in_level": observation.get('scene') == 'Level' and bool(level.get('sid')),
                "map_complete": complete, "deaths": level.get("deaths", 0),
                "frame": observation.get("frame"), "elapsed": self.metrics.elapsed(),
                "chapter_time_ticks":level.get('chapterTimeTicks'),
                "dead": bool((observation.get("player") or {}).get("dead"))}
        if obs is None:
            progress = self._current_goal_progress()
            if progress.get('frame') is not None and (values['frame'] is None or progress['frame'] >= values['frame']):
                values.update(progress)
            values["elapsed"] = self.metrics.elapsed()
        if getattr(self, 'speedrun_target_ticks', None) is not None or self._invalid_speedrun_time(observation):
            values['map_complete'] = False
        values['game_epoch'] = getattr(self, 'game_process_id', None)
        values['game_elapsed'] = values['frame']/60 if values['frame'] is not None else None
        return values

    def set_goal(self, spec, *, wait_for_entry=False):
        if getattr(self, 'map_task', None):
            raise ValueError('运行时地图任务使用原生证据，不使用文字目标')
        from .goals import validate_goal
        spec = validate_goal(spec)
        wait_for_entry = wait_for_entry or not getattr(self, '_entered_level', True)
        # An in-flight action owns the connection: use its latest progress and
        # do not wait for the whole action. Otherwise refresh a running menu's
        # frame before anchoring relative durations.
        if self.lock.acquire(blocking=False):
            try:
                obs = self.client.call('observe', image=False, entities=False, tiles=False)['obs']
                values = self.goal_values(obs)
                self._goal_progress = dict(values)
                self.goals.set(spec, values, wait_for_entry=wait_for_entry)
            finally:
                self.lock.release()
        else:
            self.goals.set(spec, self.goal_values(), wait_for_entry=wait_for_entry)

    def time_snapshot(self):
        with self.lock:
            values = self.goal_values()
            frame = values['frame']          # 没有观测也没有进度时为 None
            ticks = values.get('chapter_time_ticks')
            total_budget_s = self.cfg.budget_seconds
            result = {'version':1, 'game':{
                'sample':'cached_observation_or_progress', 'frame':frame,
                'game_process_id':values.get('game_epoch'),
                'bridge_elapsed_seconds':frame/60 if frame is not None else None,
                'chapter_elapsed_seconds':ticks/10_000_000 if ticks is not None else None},
                'real':{'elapsed_seconds':values['elapsed'], 'playing':self.metrics.playing,
                        'budget_seconds':total_budget_s,
                        'remaining_seconds':max(0.0, total_budget_s - values['elapsed'])},
                'goal':self.goals.time_status(values)}
            target_ticks = self.speedrun_target_ticks
            summit_epilogue = getattr(self.cfg, 'speedrun_summit_epilogue', False)
            if summit_epilogue and self.piece == Piece(8):
                target_ticks = self.cfg.speedrun_target_ticks
            if target_ticks is not None:
                result['speedrun'] = {'target_seconds': target_ticks / 10_000_000,
                                      'comparison': 'strictly_below',
                                      'last_attempt': self.metrics.state.speedrun_last_attempt}
                if summit_epilogue:
                    result['speedrun'].update(target_map=CHAPTER_SIDS[7], target_reached=self.piece == Piece(8))
                if self.cfg.speedrun_record_on_demand:
                    result['speedrun'].update(recording=self.speedrun_recording,
                                              practice_speed=self.cfg.play_speed,
                                              advance_speed=self._advance_speed(self.cfg.play_speed))
            return result

    def finish_user_stop(self):
        self.user_stopped = True
        obs = self.last_obs or {}
        agent = self.cfg.cutscene_mode == 'agent'
        # 停在计划外地图（哪怕已通关）不是计划通关：不清后续章节、不记分段成绩
        if (self.speedrun_target_ticks is None and not self.goals.immediate and not self._in_detour()
                and not self._invalid_speedrun_time(obs)
                and (not agent or self._agent_completion_ready(obs))
                and (self._pending_complete or (obs.get('level') or {}).get('completed'))):
            self.chapter_queue.clear()
            if agent:
                self._remember_agent_completion(obs)
            self._pending_complete=False
            if not self.done:self._chapter_complete()
            if agent:
                self._persist_completion_pending()
        if not self.done and (self._ending_pending or self._ending_agent):
            self._ending_pending = self._ending_agent = False
            self._mark_done("章节完成")         # 已通关、片尾没走完：收尾时照常跳过片尾、确认结算
        if not self.done:
            self._mark_done(self.goals.snapshot().get("stop_reason", "用户停止"))

    def _map_motion_block(self):
        task = getattr(self, 'map_task', None)
        if task:
            fault = getattr(self, '_map_task_scope_fault', None) or getattr(self, '_map_task_sync_fault', None)
            if fault:
                return fault
            if self.done or task.state['completed']:
                return '地图任务已结束'

    def cutscene(self, action: str, choice: int | None = None) -> tuple:
        if action not in {'advance','choose','skip','watch'}:
            raise ActError('剧情自动播放到下一个输入节点，无需 wait；动作须为 advance/choose/skip/watch，教学请用 act')
        with self.lock:
            if self.done or self.goals.stop_motion.is_set():raise ActError('本次试玩已结束')
            self._before_advance()
            obs=self.client.call('observe',image=False,entities=False,tiles=False)['obs']
            if (not story_pending(obs) and not (obs.get('level') or {}).get('skippingCutscene')
                    and not (action == 'watch' and self._transition_for(obs))):
                raise ActError('当前没有待处理的剧情，本次未推进游戏。watch 不是通用等待工具；'
                               '若刚死亡或重试房间且无待处理输入，可按画面选择用 act 确认或短段空输入核对恢复。'
                               '没有剧情不代表无法继续，也不足以判定任务阻塞。')
            original_options = [(item.get('index'),item.get('text')) for item in (obs.get('level') or {}).get('dialogChoices') or []]
            auto_frames, auto_notes = 0, []
            def stopped_before_confirm(reason, current, image, used=0):
                current = self._track_motion(current)
                self._update_metrics_from_obs(current)
                self._write_workspace(current)
                moved = f'已执行 {used} 帧选项移动，未发送确认输入。' if used else '未发送确认或选择输入。'
                return current, image, {'action': action, 'frames': used, 'auto_frames': auto_frames,
                    'auto_notes': auto_notes, 'story_input': story_input(current), 'story_decision': story_decision(current),
                    'skipped': False, 'scene': current.get('scene'), 'finished': self.done, 'note': reason + '，' + moved}

            if action in {'advance','choose'} and not story_input(obs):
                obs,image,auto_frames,auto_notes = self._auto_advance(obs,None,stop_for_skip=False,story_mode='agent')
                if reason := self._map_motion_block():
                    return stopped_before_confirm(reason, obs, image)

            def refuse_input(reason, moved_frames=0):
                current = self._track_motion(enrich_obs(obs))
                self._update_metrics_from_obs(current); self._write_workspace(current)
                scope = ('本次确认/选择输入未发送' if not moved_frames
                         else f'已执行 {moved_frames} 帧选项移动，确认键未发送')
                if moved_frames:
                    self.metrics.add(frames_played=moved_frames, play_game_s=time.monotonic()-started)
                raise ActError(reason + f'；{scope}，此前已自动等待 {auto_frames} 帧，新观测已保存。'
                               + '；'.join(map(str, auto_notes)))
            options=(obs.get('level') or {}).get('dialogChoices') or []
            if action in {'advance','choose'} and obs.get('scene')=='Level' and 'dialogChoices' not in (obs.get('level') or {}):
                refuse_input('推进或选择剧情需要更新桥接0.12.3，避免把分支对话误当普通翻页')
            if action in {'advance','choose'} and pause_blocks_story(obs):
                refuse_input('当前暂停菜单尚未关闭，不能把菜单确认当作对话确认')
            if action == 'advance' and options:
                refuse_input('当前有对话选项，必须用 choose 明确指定 choice，或等待/跳过整段剧情')
            if action == 'advance' and story_input(obs) not in {'dialogue','postcard','memo','confirm'}:
                refuse_input('当前不是对白、明信片、旧纸或剧情画面确认节点；角色、教学或小游戏操作请用 act')
            if action == 'choose' and story_input(obs) != 'choice':
                refuse_input('主控尚未检测到可操作的对话选项，请检查剧情节点状态')
            used=0
            started=time.monotonic()
            def log(inputs,result,observation=None):
                nonlocal used
                used += result.get('consumed',0)+result.get('loadingFrames',0)
                self._log_frames(result,expand_inputs(inputs,10000,LETTERS),'(agent处理剧情)',auto=False)
                self._handle_events(result, observation)
            def step(inputs):
                reply=self.client.call('step',inputs=inputs,stop_on=[],speed=1,image=False,
                                       entities=False,tiles=False,progress=PROGRESS_EVERY,on_event=self._on_progress)
                log(inputs,reply['result'],reply['obs'])
                return reply['obs']
            skipped=False
            if action=='skip':
                try:
                    skipped,obs,_,why=skip_by_pause_menu(self.client,on_step=log)
                except TokenMenuBoundary:
                    self.metrics.add(play_game_s=time.monotonic()-started, frames_played=used)
                    raise
            elif action=='choose':
                if original_options and original_options != [(item.get('index'),item.get('text')) for item in options]:
                    refuse_input('对话选项已改变，请重新观察后再选择')
                if type(choice) is not int or not any(item.get('index')==choice for item in options):
                    refuse_input('choice须为当前可见对话选项的index')
                signature=[(item.get('index'),item.get('text')) for item in options]
                for _ in range(len(options)*2+2):
                    level=obs.get('level') or {}
                    if [(item.get('index'),item.get('text')) for item in level.get('dialogChoices') or []] != signature:
                        refuse_input('对话选项已改变，请重新观察后再选择', used)
                    if not level.get('dialogChoiceReady'):
                        refuse_input('主控尚未检测到可操作的对话选项，请检查剧情节点状态', used)
                    current=level.get('dialogChoiceIndex')
                    if current==choice:
                        obs=step(['1,C','1']);break
                    obs=step(['1,D' if current < choice else '1,U','1'])
                    if reason := self._map_motion_block():
                        self.metrics.add(play_game_s=time.monotonic()-started, frames_played=used)
                        reply = self.client.call('observe', image=True, scope='room', fields=True)
                        return stopped_before_confirm(reason, enrich_obs(reply['obs']), reply.get('image'), used)
                else:refuse_input('未能定位对话选项，没有按确认', used)
            elif action=='advance':
                obs=step(['1,C','1'])
            self.metrics.add(play_game_s=time.monotonic()-started,frames_played=used)
            self._commit_completion(obs)
            self._note_obs_room(obs)
            if not self.done and (story_pending(obs) or not obs.get('controllable')
                                  or (obs.get('level') or {}).get('skippingCutscene')):
                obs,_,more,notes=self._auto_advance(obs,None,stop_for_skip=False,story_mode='agent',
                                                  wait_budget=max(0, AGENT_STORY_WAIT_FRAMES-auto_frames))
                auto_frames += more; auto_notes.extend(notes)
            if self.chapter_finished and not self.done and not self.goals.stop_motion.is_set():
                obs,_,_=self._enter_next_chapter(obs)
            playback = obs.get('storyPlayback')
            reply=self.client.call('observe',image=True,scope='room',fields=True)
            obs=self._track_motion(enrich_obs(reply['obs']))
            if playback:obs['storyPlayback']=playback
            self._commit_completion(obs)
            auto_notes.extend(self._take_detour_notes())
            if (note := self._completion_panel_note(obs)) and note not in auto_notes:
                auto_notes.append(note)
            self._update_metrics_from_obs(obs);self._write_workspace(obs)
            info={'action':action,'frames':used,'auto_frames':auto_frames,'auto_notes':auto_notes,
                  'story_input':story_input(obs),'story_decision':story_decision(obs),
                  'skipped':skipped,'scene':obs.get('scene'),'finished':self.done}
            if action=='skip' and not skipped:info['note']=why
            return obs,reply.get('image'),info

    def finish_goal(self, goal: str, evidence: str) -> dict:
        if getattr(self, 'map_task', None):
            raise ActError('地图任务的进度由游戏事件核验')
        if not isinstance(evidence, str) or not 1 <= len(evidence.strip()) <= 1000:
            raise ActError('请用 1～1000 字说明目标达成的具体依据')
        if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 4000:
            raise ActError('请填写用户交代的试玩目标（1～4000 字）')
        with self.lock:
            if self.done:
                raise ActError('本次试玩已结束')
            if self.speedrun_target_ticks is not None:
                raise ActError('本次整章速通时间目标由主控核验，须有效通关且用时严格低于目标。')
            values = self.goal_values()
            if not self._entered_level and not values['in_level']:
                raise ActError('本次试玩尚未进入关卡，请先进入关卡再提交达成报告')
            registered = self.goals.snapshot()
            if (not registered.get('active') and self.cfg.play_scope != 'visited'
                    and getattr(self.cfg, 'completion_policy', 'stop') == 'stop'):
                remaining = ([] if self.chapter_finished or self.piece is None else [self.piece]) + \
                    [Piece.of(piece) for piece in self.chapter_queue]
                if remaining:
                    targets = '；'.join(piece_label(piece, self._table) for piece in remaining)
                    raise ActError(f'当前仍需由主控核验章节或分段完成，剩余计划：{targets}。'
                                   '已完成旧目标或提交文字依据不能替代当前计划通关；'
                                   '如用户另有可提前结束的独立文字目标，须先明确登记')
            try:
                report = self.goals.report_completion(goal.strip(), evidence.strip(), values)
            except ValueError as exc:
                raise ActError(str(exc)) from exc
            self.goal_reported_at = time.monotonic()
            self._mark_done("已接受智能体的目标达成报告")
            return report

    def stop_run(self, reason: str) -> dict:
        """确认后记录任务阻塞并暂停，章节内保持冻结，菜单正常运行。
        暂停由 HUD 控制器提供（request_pause）；没有控制器时（例如测试）只记下报告。"""
        reason = " ".join((reason or "").split())
        code = None
        if confirmation := re.match(r'确认阻塞\s*([0-9a-fA-F]{12})\s*[:：]\s*', reason):
            code = confirmation.group(1).lower()
            reason = reason[confirmation.end():]
        if not reason:
            raise ActError('报告任务阻塞必须说明原因')
        fields = re.split(r'\s*[:：]\s*', reason, maxsplit=1)
        category, detail = fields[0], fields[-1]
        if len(detail) > STOP_REASON_MAX:
            raise ActError(f'阻塞说明有 {len(detail)} 字，请压缩到 {STOP_REASON_MAX} 字以内')
        with self.lock:
            if self.done or self.goals.stop_motion.is_set():
                raise ActError('本次试玩已结束或正在按目标收尾')
            obs = self.last_obs or {}
            frame = obs.get('frame')
            failure = getattr(self.client, 'last_call_failure', None)
            transition = self._transition_for(obs, remember=False)
            progress = transition.progress(frame) if transition else None
            guard = getattr(self, 'control_guard', None)
            control_note = guard() if guard else None
            # 主控自己核实了游戏进程已退出：不再提示等过渡，报告也不必逐次确认。
            game_gone = self.game_exit_notice()
            if (progress and progress['remaining_frames'] and self.client is not None and not failure and not game_gone
                    and not getattr(self, 'reload_observation_required', False) and not control_note):
                self._stop_confirmation = None
                return self._stop_diagnostic('recovery_available', reason, frame, progress)
            level, player = obs.get('level') or {}, obs.get('player') or {}
            state = (self._transition_epoch(), obs.get('scene'), self._transition_identity(obs, level),
                     story_input(obs), story_decision(obs), obs.get('controllable'),
                     level.get('screenWipe'), level.get('deaths'), level.get('completed'),
                     bool(level.get('paused') or obs.get('pauseMenu')), player.get('dead'),
                     player.get('state') if not obs.get('controllable') else None)
            # Repeated retries of the same failed bridge command can have different request IDs.
            evidence = (state, self._stop_motion_revision, failure[0] if failure else None,
                        self.goals.snapshot()['revision'], self.piece, tuple(self.chapter_queue), game_gone)
            if (type(frame) is int or failure) and evidence == self._last_stop_evidence:
                return self._stop_diagnostic('duplicate', reason, frame, progress, control_note=control_note)
            try:
                categories = load_stop_categories()
            except (OSError, ValueError) as exc:
                raise ActError(f'阻塞分类配置无法读取：{exc}') from exc
            if self._stop_confirmation is not None:
                pending_category, pending_rule = self._stop_confirmation[0][:2]
                if categories.get(pending_category) != pending_rule:
                    self._stop_confirmation = None
            rule = categories.get(category) if len(fields) == 2 else None
            if rule is None:
                if len(reason) > STOP_REASON_MAX:
                    raise ActError(f'阻塞说明有 {len(reason)} 字，请压缩到 {STOP_REASON_MAX} 字以内')
                result = self._stop_diagnostic('classification_required', reason, frame, progress)
                return {**result, 'categories': [
                    {'id': key, 'label': item.label, 'criterion': item.criterion, 'required_steps': item.required_steps}
                    for key, item in categories.items()]}
            reason = detail.strip()
            if not reason:
                raise ActError('报告任务阻塞必须在类别之后说明原因')
            required = rule.required_steps
            scope = (category, rule, evidence)
            if self._stop_confirmation is None or self._stop_confirmation[0] != scope:
                self._stop_confirmation = (scope, 1, secrets.token_hex(6))
            _, step, expected = self._stop_confirmation
            if not game_gone and (code != expected or step + 1 < required):
                if code == expected:
                    step += 1
                    expected = secrets.token_hex(6)
                    self._stop_confirmation = (scope, step, expected)
                result = self._stop_diagnostic('confirmation_required', reason, frame, progress, category=category,
                                               step=step, required_steps=required)
                return {**result, 'category_label': rule.label, 'criterion': rule.criterion,
                        'confirmation_prefix': f'确认阻塞 {expected}：{category}：'}
            reports = list((self.agent_stop or {}).get('reports') or [])
            reports.append({'reason': reason, 'category': category, 'wall': time.time(), 'decision': self.decision_index})
            report = {'reason': reason, 'category': category, 'source': 'agent', 'reports': reports}
            write_json(self.run_dir / 'agent_stop.json', report, indent=2)
            self.agent_stop = report
            self._last_stop_evidence = evidence
            self._stop_confirmation = None
        pause = getattr(self, 'request_pause', None)
        paused = bool(pause and pause(reason))
        return {'status': 'reported', 'reason': reason, 'category': category, 'category_label': rule.label,
                'source': 'agent', 'paused': paused,
                'finished': False, 'completed': False}

    def _stop_diagnostic(self, status, reason, frame, progress, *, control_note=None, category=None,
                         step=None, required_steps=None):
        result = {'status': status, 'reason': reason, 'source': 'agent', 'frame': frame,
                  'transition': progress, 'paused': False, 'finished': False, 'completed': False}
        if isinstance(control_note, str) and control_note:
            result['control_note'] = control_note
        if category is not None:
            result['category'] = category
        if step is not None:
            result.update(step=step, required_steps=required_steps)
        try:
            with (self.run_dir/'stop_run_diagnostics.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps({**result, 'wall': time.time(), 'decision': self.decision_index},
                                        ensure_ascii=False) + '\n')
        except OSError as exc:
            print(f'[run] 阻塞诊断未写入：{exc}', flush=True)
        return result

    def mark_speedrun_recording(self) -> None:
        self.speedrun_recording = True
        self.metrics.update(speedrun_recording=True)

    def start_speedrun_recording(self) -> str:
        from .recording import RecordingError
        with self.lock:
            if not self.cfg.speedrun_record_on_demand or self.open_speedrun_recording is None:
                raise ActError('当前任务未开启限时整章速通。')
            if self.done or self.goals.stop_motion.is_set():
                raise ActError('任务已停止，未开启录像。')
            self._require_reload_observation()
            if self.speedrun_recording:
                return '录像已经开启，仍使用同一录像。请从目标章首开始或继续当前正式跑。'
            if self.speedrun_recording_uncertain:
                raise ActError('开录状态待核验；请正常续跑恢复交接。')
            obs = self.client.call('observe', image=False, fields=False)['obs']
            if (not self._at_chapter_menu(obs) or (obs.get('save') or {}).get('slot') != self.cfg.save_slot
                    or obs.get('saving') is not False):
                raise ActError('请回到本次存档的稳定选章界面，等存档写入完成后再开启录像。')
            ticket = REQUEST_TICKET.get()
            if ticket is not None and (reason := ticket.refused()):
                raise ActError(reason)

            def authorize_request():
                if self.goals.stop_motion.is_set():
                    raise ActError('已请求停止，开录指令未发送。')
                if ticket is not None:
                    ticket.before_input()

            try:
                self.open_speedrun_recording(authorize_request)
            except (RecordingError, OSError, RuntimeError) as exc:
                raise ActError(f'未确认开启录像。{exc}') from exc
            self.mark_speedrun_recording()
            return '录像已开启并进入锁步。请选择目标章节及正确面别，从章首执行准备好的输入。'

    def _advance_speed(self, speed: int) -> int:
        return 1 if getattr(self, 'speedrun_recording', False) else speed

    def practice_savestate(self, action: str, slot: int | None = None) -> dict:
        from tools.cutscene import QUIET
        if action not in {'status', 'save', 'load'} or (action != 'status' and (type(slot) is not int or slot not in {1, 2})):
            raise ActError('请选择 status、save 或 load；存读档使用槽位 1 或 2。')
        with self.lock:
            from .modes import practice_savestate_offered
            if not practice_savestate_offered(self.cfg):
                raise ActError('练习存读档只在速通模式的单章或顺序试玩、允许重启章节时提供。')
            if not getattr(self, 'practice_savestate_supported', False):
                raise ActError('练习存读档需要 Bridge 1.16.0 与本机 Speedrun Tool 3.29.2 或兼容版本。')
            if action == 'status':
                return {'slots': self.client.call('practice_savestate', action=action)['slots'],
                        'recording': self.speedrun_recording}
            if self.speedrun_recording or self.speedrun_recording_uncertain:
                raise ActError('正式录像期间停用练习存读档。')
            if self.done or self.goals.stop_motion.is_set():
                raise ActError('试玩已停止，未发送练习存读档。')
            self._require_reload_observation()
            before = self.client.call('observe', **QUIET)['obs']
            piece = self.piece
            if piece is None or before.get('scene') != 'Level':
                raise ActError('请先进入本次的目标关卡。')
            if (ticket := REQUEST_TICKET.get()) is not None:
                ticket.before_input()
            try:
                reply = self.client.call('practice_savestate', action=action, slot=slot,
                                         file_slot=self.cfg.save_slot, sid=CHAPTER_SIDS.get(piece.chapter),
                                         mode={'A': 0, 'B': 1, 'C': 2}[piece.side],
                                         scope='room', **QUIET, allow_reconnect=False)
                obs = reply['obs']
                if action == 'load':
                    self._after_state_change(obs, (reply['held_keys'], reply['input_format']), practice_load=True)
            except (RuntimeError, OSError, ValueError, KeyError) as exc:
                if action == 'load':
                    if not getattr(self, 'reload_observation_required', False):
                        self.reload_epoch = getattr(self, 'reload_epoch', 0) + 1
                    self.reload_observation_required = self.practice_load_observation = True
                    self.practice_load_unconfirmed = True
                raise ActError(f'练习存读档未确认：{exc}。请先默认 observe 核对当前状态。') from exc
            level = obs.get('level') or {}
            return {'action': action, 'slot': slot, 'room': level.get('room'), 'frame': obs.get('frame'),
                    'chapter_time_valid': level.get('chapterTimeValid'),
                    'held_keys': reply['held_keys']}

    def goto_room(self, room: str | None = None, spawn_index: int | None = None) -> dict:
        from .action_policy import permissions_for
        from .recording import RecordingHalt
        from tools.cutscene import QUIET
        from tools.menu_navigation import checked_step

        if room is not None and (not isinstance(room, str) or not room.strip() or len(room) > 120):
            raise ActError('房间名须为 1～120 字。')
        if spawn_index is not None and (room is None or type(spawn_index) is not int or spawn_index < 0):
            raise ActError('指定重生点时须提供房间名和从 0 起算的整数 spawn_index。')
        with self.lock:
            if self.speedrun_recording_uncertain:
                raise ActError('开录状态待核验，未发送换房操作。')
            if self.done or self.goals.stop_motion.is_set():
                raise ActError('任务已停止，未发送操作。')
            if self._pending_complete:
                raise ActError('这次有效通关还在等主控核验（回到选章地图后核验并写进分段成绩），未发送操作。')
            if self.chapter_finished:
                target = self.navigation.target
                if getattr(self, '_target_switch_pending', False) and target is not None:
                    raise ActError(f'目标已切换为{self._piece_place(target)}，还没从选章界面进入：先进入新目标的章首，'
                                   '主控确认入场后才能用 goto_room，未发送操作。')
                raise ActError('这一截已完成，进入下一截后才能用 goto_room，未发送操作。')
            if not self._requires_single_run() or not permissions_for(self.cfg).restart_chapter:
                raise ActError('此工具需要整章速通和重启章节权限，未发送操作。')
            self._require_reload_observation()
            before = self.client.call('observe', **QUIET)['obs']
            level = before.get('level') or {}
            piece = self.piece
            sid, side = level.get('sid'), level.get('side')
            slot = (before.get('save') or {}).get('slot')
            if (before.get('scene') != 'Level' or level.get('completed') or piece is None
                    or sid != CHAPTER_SIDS.get(piece.chapter) or side != piece.side
                    or slot is None or slot != self.cfg.save_slot):
                raise ActError('请先在本次存档进入目标章节及面别，未发送操作。')
            attempt = level.get('chapterSessionId')
            if not self.speedrun_practice_supported or type(attempt) is not int:
                raise ActError('房间练习需要桥接 1.13.0 或更新版本，未发送操作。')
            where = {'slot': slot, 'sid': sid, 'mode': {'A': 0, 'B': 1, 'C': 2}[side]}
            supports_spawns = self.speedrun_spawn_selection
            if not supports_spawns and (room is None or spawn_index is not None):
                raise ActError('列出房间和指定重生点需要 Bridge 1.15.0 或更新版本。')
            if room is None:
                result = self.client.call('speedrun_goto_room', **where)
                return {'map': sid, 'side': side, 'rooms': result['rooms']}
            self._before_advance()
            if self.goals.stop_motion.is_set():
                raise ActError('已请求停止，换房未发送。')
            if (ticket := REQUEST_TICKET.get()) is not None:
                ticket.before_input()
            obs = before
            started = time.monotonic()
            sent = False
            try:
                if spawn_index is not None:
                    where['spawn_index'] = spawn_index
                command = 'speedrun_goto_room' if supports_spawns else 'speedrun_practice_room'
                reply = self.client.call(command, room=room, **where, allow_reconnect=False)
                sent = True
                for _ in range(60):
                    current = obs.get('level') or {}
                    if (obs.get('scene') == 'Level' and type(current.get('chapterSessionId')) is int
                            and current['chapterSessionId'] != attempt):
                        break
                    if obs.get('scene') not in {'Level', 'LevelLoader', 'LevelExit', 'LevelEnter', 'IntroVignette'}:
                        raise ActError(f'已停在 {obs.get("scene")}，没有继续发送输入。')
                    obs = checked_step(self.client, ['6'], speed=1, scope='room', **QUIET)['obs']
                current = obs.get('level') or {}
                if (obs.get('scene') != 'Level' or current.get('chapterSessionId') in {None, attempt}
                        or (current.get('sid'), current.get('side'), (obs.get('save') or {}).get('slot')) != (sid, side, slot)
                        or current.get('room') != room or current.get('chapterTimeValid') is not False):
                    raise ActError('未核实到目标练习房间及灰计时。')
                if spawn_index is not None and (not reply.get('spawn') or obs.get('respawnPoint') != reply['spawn']):
                    raise ActError('已核实换房和灰计时，但未核实到指定重生点。')
            except (RecordingHalt, TokenMenuBoundary):
                raise
            except (RuntimeError, OSError, ActError) as exc:
                try:
                    obs = self.client.call('observe', **QUIET)['obs']
                except (RuntimeError, OSError, ValueError):
                    sent = sent or isinstance(exc, OSError)
                raise ActError(f'速通操作未确认：{exc}。若已发生转场，请先 observe 核对，勿直接重试。') from exc
            finally:
                consumed = max(0, (obs.get('frame') or 0) - (before.get('frame') or 0))
                if consumed or sent or obs.get('scene') != before.get('scene'):
                    self.metrics.add(auto_game_s=time.monotonic() - started, frames_auto=consumed)
                    self._held_input = ('', 'celeste_ai')
                    self._last_positions, self._last_room = {}, None
                    self._collision_png = None
                    try:
                        obs = self.client.call('observe', image=False, scope='room', fields=True)['obs']
                    except (RuntimeError, OSError, ValueError):
                        pass
                    obs = enrich_obs(obs)
                    self._note_map(obs)
                    self._update_metrics_from_obs(obs)
                    self._write_workspace(self._track_motion(obs))
                    self._start_freeze()
            return {'map': sid, 'side': side, 'room': room,
                    'spawn_index': spawn_index, 'respawn_point': obs.get('respawnPoint'),
                    'attempt': current['chapterSessionId'], 'previous_attempt': attempt,
                    'previous_chapter_ticks': level.get('chapterTimeTicks'),
                    'previous_chapter_time_valid': level.get('chapterTimeValid'),
                    'chapter_time_valid': current['chapterTimeValid'], 'frame': obs.get('frame')}

    def switch_target(self, chapter, side: str = 'A') -> dict:
        """（--free-target）智能体自己切换本次速通的目标章节与面。新目标排进导航队列，等智能体自己从选章界面进入后确认，
        与换到计划里的下一截同一套机制：入场门禁、goto_room、练习存读档与有效通关随之按新目标；主控不代按、不传送。"""
        from .config import SIDES, SIDE_CHAPTERS
        from .travel import chapter_id
        if not getattr(self.cfg, 'free_target', False):
            raise ActError('本次运行没有开放切换目标（--free-target），未切换。')
        try:
            number = chapter_id(chapter)
        except (TypeError, ValueError) as exc:
            raise ActError(f'章节无效：{exc}') from exc
        side = str(side or 'A').strip().upper()
        if number not in CHAPTER_SIDS or number == 8:
            raise ActError('章节须为本项目的官方章节编号：序章 0，第一至第七章 1～7，核心 9，告别 10；'
                          '8 是只有剧情的尾声，不能作为速通目标（人类 TAS 文件里的 8A/8B/8C 是核心，对应这里的 9），未切换。')
        if side not in SIDES or (side != 'A' and number not in SIDE_CHAPTERS):
            raise ActError(f'{chapter_name_by_id(number)}没有 {side} 面，未切换。')
        target = Piece(number, side=side)
        with self.lock:
            if self.done or self.goals.stop_motion.is_set():
                raise ActError('任务已停止，未切换目标。')
            if self._pending_complete or self._ending_pending or self._ending_agent:
                raise ActError('正在确认通关或走片尾，未切换目标；结算完成后再切换。')
            navigation = self.navigation
            previous = navigation.target
            if navigation.switching and navigation.current == target:
                navigation.queue, navigation.switching = [], False       # 还没进入新目标就切回原目标：撤销切换
                cancelled = True
            elif not navigation.switching and navigation.current == target:
                raise ActError(f'{self._piece_place(target)}已经是当前目标，未切换。')
            else:
                navigation.queue, navigation.switching, navigation.left_previous = [target], True, False
                cancelled = False
            self._target_switch_pending = navigation.switching
            self._save_chapter_plan()
        label = self._piece_place(target)
        record = {'wall': time.time(), 'from': None if previous is None else previous.row(), 'to': target.row(),
                  'cancelled': cancelled}
        try:
            with (self.run_dir / 'target_switch.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        except OSError as exc:
            log_exception('target_switch', exc, stack=False)
        print(f"[run] 智能体切换目标：{label}{'（撤销未完成的切换）' if cancelled else ''}", flush=True)
        note = (f'已撤销切换，目标仍是{label}。' if cancelled else
                f'目标已改为{label}：入场门禁、goto_room、练习存读档与有效通关从现在起都按它算，原目标这一趟不再计入。'
                f'主控不代为换图：请自己用暂停菜单返回地图、在选章界面进入{label}（存档里要已解锁）；进入后主控确认并开始按新目标计时。')
        return {'target': {'chapter': number, 'side': side, 'label': label}, 'pending_entry': not cancelled, 'note': note}

    def console_command(self, command: str) -> dict:
        """（--console-unlock）执行游戏自己的控制台命令，只放行解锁关卡的 cheat 与心数的 hearts [数量]。
        在从章首开始、计时有效的关卡里拒绝；不推进游戏。"""
        from tools.cutscene import QUIET
        if not getattr(self.cfg, 'console_unlock', False):
            raise ActError('本次运行没有开放控制台命令（--console-unlock），未执行。')
        if not isinstance(command, str) or not command.strip() or len(command) > 40:
            raise ActError('命令须为 1～40 字，例如 "cheat" 或 "hearts 24"，未执行。')
        name, *args = command.split()
        name = name.lower()
        if name not in CONSOLE_COMMANDS:
            raise ActError('只放行 cheat（解锁全部章节与面）与 hearts [数量]（设定水晶之心数量），未执行。')
        if name == 'cheat' and args:
            raise ActError('cheat 不带参数，未执行。')
        if name == 'hearts' and (len(args) > 1 or (args and not (args[0].isascii() and args[0].isdigit()
                                                                     and int(args[0]) <= 999))):
            raise ActError('hearts 只接受一个 0～999 的数量（不写即全部），未执行。')
        with self.lock:
            if self.done or self.goals.stop_motion.is_set():
                raise ActError('任务已停止，未执行。')
            if name not in getattr(self, 'console_commands_supported', []):
                raise ActError('控制台命令需要桥接 1.29.0 或更新版本，未执行。')
            obs = self.client.call('observe', **QUIET)['obs']
            level = obs.get('level') or {}
            if obs.get('scene') == 'Level' and level.get('chapterTimeValid') and not level.get('completed'):
                raise ActError('当前是从章首开始、计时有效的关卡，不能用控制台命令；先返回地图，'
                               '或进入练习（goto_room 等让计时变灰）后再用。未执行。')
            reply = self.client.call('console_command', name=name, args=args)
        record = {'wall': time.time(), 'command': name, 'args': args, 'scene': obs.get('scene'),
                  'map': level.get('sid'), 'side': level.get('side'), 'room': level.get('room'),
                  'result': {key: reply.get(key) for key in ('cheat_mode', 'hearts', 'unlocked_areas', 'unlocked_modes', 'slot')}}
        try:
            with (self.run_dir / 'console_commands.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        except OSError as exc:
            log_exception('console_command', exc, stack=False)
        print(f"[run] 控制台命令：{command.strip()} → 作弊模式 {reply.get('cheat_mode')}，水晶之心 {reply.get('hearts')}", flush=True)
        result = {key: reply.get(key) for key in ('command', 'slot', 'level_set', 'cheat_mode_before', 'cheat_mode',
                                                  'hearts_before', 'hearts', 'unlocked_areas', 'unlocked_modes')}
        result['note'] = ('改动先留在游戏内存里，游戏下一次保存时写进存档。'
                          + ('作弊模式打开时已解锁全部章节与 B／C 面；作弊模式下各章章首会出现金草莓，'
                             '带着它死亡会回到章首。' if name == 'cheat' else '核心的心门按心数开。'))
        return result

    def exit_level(self, reason: str, finish_run: bool = False) -> dict:
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 120:
            raise ActError('退出原因须为1～120字')
        if type(finish_run) is not bool:
            raise ActError('finish_run 须为布尔值；只有用户明确结束整次试玩时才设为 true')
        with self.lock:
            if self.done or self.goals.stop_motion.is_set():
                raise ActError('本次试玩已停止，不能继续操作菜单')
            from .action_policy import permissions_for
            permissions = permissions_for(self.cfg)
            if self._in_detour() and not permissions.return_to_map:
                permissions = permissions.update({'return_to_map': True})   # 还在计划外地图里：总能返回地图离开它
            if not (permissions.return_to_map or (finish_run and permissions.save_quit)):
                raise ActError('主控禁止本次返回地图；没有执行菜单输入。请先报告并等待用户开放返回地图权限，不能改用保存退出绕过。'
                               if not finish_run else '主控禁止未通关返回地图或保存退出；没有执行菜单输入，请等待用户处理')
            self._before_advance()
            self.metrics.update(status='auto',thought=reason.strip())
            before = (self.last_obs or {}).get('frame',0)
            started = time.monotonic()
            exit_ids = (('menu_pause_return', 'intro_vignette_quit') if permissions.return_to_map else ()) + \
                       (('menu_pause_savequit',) if finish_run and permissions.save_quit else ())
            current = self.client.call('observe', image=False, entities=False, tiles=False)['obs']
            before = current.get('frame', before)
            if not finish_run:
                self._commit_completion(current)
                if self.done or self.goals.stop_motion.is_set():
                    self._update_metrics_from_obs(current)
                    self._write_workspace(self._track_motion(enrich_obs(current)))
                    raise ActError('任务或停止目标已结束，退出菜单输入未发送；请查看当前状态')
            already_exited = current.get('scene') == 'Overworld'
            from tools.menu_navigation import MenuActionBlocked, MenuPromptRequired
            try:
                obs = current if already_exited else leave_level_by_pause_menu(self.client, allowed_exit_ids=exit_ids)
                if obs.get('scene') != 'Overworld':
                    raise RuntimeError('退出尚未完成')
            except TokenMenuBoundary:
                latest = self.token_last_observation[0] if self.token_last_observation else self.last_obs or {}
                self.metrics.add(auto_game_s=time.monotonic()-started,
                                 frames_auto=max(0, latest.get('frame', before)-before))
                raise
            except (RuntimeError, OSError) as exc:
                # A failure can follow real menu inputs. Publish the observed
                # state without retrying an exit or losing the pending target.
                observed = exc.obs if isinstance(exc, (MenuActionBlocked, MenuPromptRequired)) else None
                if not observed:
                    try:
                        observed = self.client.call('observe', image=False, entities=False, tiles=False)['obs']
                    except (RuntimeError, OSError):
                        observed = None
                consumed = max(0, observed.get('frame', before)-before) if observed else None
                if observed:
                    self.metrics.add(auto_game_s=time.monotonic()-started, frames_auto=consumed)
                    self.navigation.note_scene(observed)
                    self._update_metrics_from_obs(observed)
                    self._write_workspace(self._track_motion(enrich_obs(observed)))
                    self.goals.check(self.goal_values(observed))
                scope = f'已观测推进 {consumed} 帧' if consumed is not None else '无法确认已推进帧数'
                raise ActError(f'{exc}；{scope}。退出未确认成功，任务未结束，未重发退出；先 observe 核对当前界面再决定操作。') from exc
            self.metrics.add(auto_game_s=time.monotonic()-started,
                             frames_auto=max(0,obs.get('frame',before)-before))
            self.last_obs, self.end_scene = obs, obs['scene']
            self.navigation.note_scene(obs)
            if finish_run:
                self.chapter_queue.clear()
                self.user_stopped = True
                self._mark_done('agent 退出关卡')
            else:
                # Returning is navigation, never evidence of completing a map.
                # Only an already-observed native completion can commit here.
                self._commit_completion(obs)
            self._update_metrics_from_obs(obs)
            self._write_workspace(self._track_motion(enrich_obs(obs)))
            self.goals.check(self.goal_values(obs))
            self._start_freeze()
            result = {'exited':True,'scene':obs['scene'],'completed':False,'run_finished':self.done,
                      'finish_run':finish_run,'already_exited':already_exited,
                      'stop_requested':self.goals.stop_motion.is_set(),'navigation':self.chapter_plan(),
                      'save':self.cfg.save,'save_slot':self.cfg.save_slot,'reason':reason.strip()}
            (self.run_dir/'exit_level.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
            return result

    def travel(self, chapter, checkpoint, thought: str) -> tuple[dict, str | None, list[str]]:
        """智能体请求主控代为换图（travel 工具，计划外地图开关打开时注册，见 travel.py）。核对目标在存档里已解锁，
        然后按玩家的那几步代按：关卡里用暂停菜单返回地图，在选章地图上选章节、打开面板、选 A 面和检查点、进入，
        停在第一帧可操作时交回。换图期间智能体不操作，地图上不再出现它边看边想的空转画面。
        思考僵直不在这里结算：换图前后的思考照常算进下一次 act。"""
        from .action_policy import controller_navigation, permissions_for
        from .travel import available, locked_reason, panel_position, read_progress, resolve
        from enter_save import travel_to  # noqa: WPS433（tools 目录已在 sys.path 里）
        self._require_reload_observation()
        if self.done:
            raise ActError(f"本次试玩已结束（{self.done_reason}），请结束本轮。")
        thought = (thought or "").strip()
        if not thought:
            raise ActError("thought 不能为空：用一两句话说明为什么去")
        thought, thought_note = fit_thought(self.cfg, thought)
        from .segments import load_table
        table = self._table or load_table()
        try:
            dest = resolve(table, chapter, checkpoint)
        except ValueError as exc:
            raise ActError(str(exc)) from exc
        with self.lock:
            if self.goals.stop_motion.is_set():
                raise ActError('已请求停止，本次换图未执行')
            plan_maps = self._plan_maps()
            plan_sids = {sid for sid, side in plan_maps if side == 'A'}     # travel 只去 A 面
            if not detour_enabled(self.cfg) and dest.sid not in plan_sids:
                raise ActError('计划外地图已被用户关闭：travel 只能回到计划章节')
            if self._pending_complete or self._ending_pending or self._ending_agent or self._detour_ending:
                # 通关待确认或片尾还没走完：先按原来的流程收尾，主控要看见选章地图那一帧才能正确记成绩、结束或换截
                raise ActError('刚通关的章节还在收尾（片尾、结算或回地图没走完），换图未执行；先按当前导航与剧情模式走完结算'
                               '（主控托管时先 observe，主控会代为走完），回到选章地图后再用 travel')
            current = self.client.call('observe', image=False, entities=False, tiles=False)['obs']
            level = current.get('level') or {}
            if self.cfg.cutscene_mode == 'agent' and current.get('scene') == 'AreaComplete':
                raise ActError('现在是结算画面：智能体自理模式下结算由你自己确认，确认回到选章地图后再用 travel')
            if (current.get('scene') == 'Level' and level.get('sid') == dest.sid and (level.get('side') or 'A') == 'A'
                    and dest.sid in plan_sids and not permissions_for(self.cfg).restart_chapter):
                raise ActError('你正在计划章节里：用 travel 重进计划章节等于重启章节，本次没有这项权限，换图未执行')
            target_piece = next((p for p in (self.navigation.target, self.navigation.current)
                                 if p is not None and p.side == 'A' and CHAPTER_SIDS.get(p.chapter) == dest.sid), None)
            if target_piece is not None and target_piece.end is not None and dest.checkpoint >= target_piece.end:
                raise ActError('计划这一截在这个检查点或之前结束，travel 不能直接进到终点，换图未执行；请从这一截的起点或其间的检查点进入')
            try:
                progress = read_progress((current.get('save') or {}).get('file'))
            except (OSError, ValueError, ET_ERRORS) as exc:
                raise ActError(f'读不到存档的解锁进度（{exc}），换图未执行') from exc
            locked = locked_reason(progress, dest)
            if locked:
                raise ActError(f'{locked}，换图未执行。存档里可去的：{available(table, progress)}')
            self._commit_completion(current)
            if self.done or self.goals.stop_motion.is_set():
                self._update_metrics_from_obs(current)
                raise ActError('任务或停止目标已结束，换图未执行；请查看当前状态')
            self._before_advance()
            self.metrics.set_thought(thought, formal=True)
            self.travels = getattr(self, 'travels', 0) + 1
            try:
                publish(self.run_dir, f"travel:{self.travels}", thought,
                        kind="正式思考" if getattr(self.cfg, "formal_thought", False) else "尝试")
            except OSError:
                pass
            self.metrics.update(status='auto')
            # 从计划章节 A 面的会话里离开：这段会话的章节计时在离开时就结算（不靠回来时"计时倒退"去认）
            departing_plan = (self._classifying() and current.get('scene') == 'Level'
                              and (level.get('sid'), level.get('side') or 'A') in plan_maps and not level.get('completed'))
            plan_ticks = int(level.get('chapterTimeTicks') or 0) if departing_plan else 0
            passed_map = []

            def on_map(map_obs):
                passed_map.append(True)
                self.navigation.note_scene(map_obs)     # 已经离开原关卡（换下一截时的确认要求先离开）

            def panel_slot(map_obs):
                # 返回地图时游戏刚写完存档：重读一次，面板按存档里检查点的记录顺序列出（含这次离开前新到的）
                try:
                    return panel_position(table, read_progress((map_obs.get('save') or {}).get('file')), dest)
                except (OSError, ValueError, ET_ERRORS) as exc:
                    raise RuntimeError(f'回到地图后读不到存档里的检查点（{exc}）') from exc
            started = time.monotonic()
            print(f"[run] 智能体请求换图：{dest.label}", flush=True)
            try:
                with controller_navigation(self.client, self.cfg, sid=dest.sid, slot=self.cfg.save_slot):
                    travel_to(self.client, self.cfg.save, dest.chapter, panel_slot, save_slot=self.cfg.save_slot,
                              cutscene_mode=self.cfg.cutscene_mode, should_stop=self.goals.stop_motion.is_set,
                              on_map=on_map)
                failure = None
            except TokenMenuBoundary:
                self.metrics.add(auto_game_s=time.monotonic()-started)
                raise
            except (RuntimeError, OSError) as exc:
                failure = exc
            self.metrics.add(auto_game_s=time.monotonic() - started)
            reply = self.client.call('observe', image=True, scope='room', fields=True)
            obs, image = enrich_obs(reply['obs']), reply.get('image')
            state = self.metrics.state
            if departing_plan and passed_map and not state.piece_done:
                banked = int(state.plan_banked_ticks or 0) + max(int(state.plan_session_ticks or 0), plan_ticks)
                self.metrics.update(plan_banked_ticks=banked, plan_session_ticks=0)
                print(f"[run] 离开计划章节：此前累计 {fmt_ticks(banked)}", flush=True)
            self.navigation.note_scene(obs)
            self._note_map(obs)
            entering = obs.get('scene') in ('LevelEnter', 'IntroVignette') and self.cfg.cutscene_mode == 'agent'
            arrived = entering or (obs.get('scene') == 'Level' and (obs.get('level') or {}).get('sid') == dest.sid
                                   and ((obs.get('level') or {}).get('side') or 'A') == 'A')
            if failure is not None or not arrived:
                why = str(failure) if failure is not None else '没有停在目标地图里'
                notes = [f'主控换图没有完成（{why}）；没有重试。请先看这次观测确认停在哪里，再决定下一步。']
            elif entering:
                notes = [f'主控已进入{dest.label}，停在入场画面：智能体自理模式下由你自己确认（cutscene 或 act）。']
            else:
                level = obs.get('level') or {}
                room = level.get('room')
                ready = obs.get('controllable') and not (level.get('skippingCutscene') or story_input(obs))
                status = '角色可操作，游戏冻结中；继续游玩。' if ready else '请查看当前观测，按界面状态继续。'
                notes = [f'主控已把你送到{dest.label}：现在在房间 {room}。{status}']
                if dest.checkpoint > 0 and dest.room and room != dest.room:
                    notes.append(f'注意：进到的房间 {room} 不是这个检查点的房间 {dest.room}，请先看观测确认位置。')
            if self.chapter_finished and not self.done and obs.get('scene') == 'Level':
                piece = self.navigation.target
                if piece is not None and self._confirm_next_entry(obs, require_departure=True):
                    notes.append(f'已确认你进入{self._piece_place(piece)}。{self._piece_goal(piece)}')
            notes += self._take_detour_notes()
            self.goals.check(self.goal_values(obs))
            self._write_sim_state()
        record = {'travel': self.travels, 'wall': time.time(), 'chapter': dest.chapter, 'checkpoint': dest.checkpoint,
                  'room': dest.room, 'arrived': arrived and failure is None,
                  'at': {'scene': obs.get('scene'), 'sid': (obs.get('level') or {}).get('sid'),
                         'room': (obs.get('level') or {}).get('room')},
                  'error': None if failure is None else str(failure), 'thought': thought}
        try:
            with (self.run_dir / 'travel.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        except OSError:
            pass
        obs = self._track_motion(obs)
        self._update_metrics_from_obs(obs)
        self._write_workspace(obs)
        if thought_note:
            notes.append(thought_note)
        return obs, image, notes

    def _handle_events(self, result: dict, obs=None) -> None:
        if obs:
            self._ingest_transition(obs, result)
        for e in result.get("events", []):
            if e["type"] == "death":
                if self._seeker_act:
                    # PlayerSeeker 碰到 Madeline：游戏用 Die(registerDeathInStats: false) 结束这一段，不计死亡
                    self._seeker_death = True
                    continue
                if 'registeredDeaths' not in result:
                    # Compatibility with bridges before 1.10.1. New replies
                    # are counted once in after_step, including menu helpers.
                    self.metrics.add(deaths=1)
            elif e['type'] == 'room':
                # 同一次推进里先换房再在新房间死亡：死亡建立的重生等待不能被更早的换房事件清掉
                wait = getattr(self, '_transition_wait', None)
                if wait is None or type(e.get('frame')) is not int or e['frame'] >= wait.start_frame:
                    self._transition_wait = None
            elif e["type"] == "complete" and not getattr(self, "map_task", None):
                if self._requires_single_run() and (e.get('detail') == 'invalid_chapter_time'
                                                    or self._invalid_speedrun_time(obs)):
                    continue
                if self._in_detour():
                    # 计划外地图通关：只记绕行成绩，不登记计划的待确认通关、不结束本次试玩
                    if not self.done:
                        self._detour_complete()
                elif self.speedrun_target_ticks is not None:
                    continue  # 此事件未附最终章计时，交给 _commit_completion 的完整观测。
                elif self.cfg.cutscene_mode == 'agent':
                    if not self._pending_complete:
                        self._pending_complete=True
                        self._persist_completion_pending()
                else:self._chapter_complete()

    def append_map_goal(self, goal, expected_total):
        with self.lock:
            if not self.map_task or self.done or self.client is None or self.goals.stop_motion.is_set():
                raise ValueError('当前没有进行中的地图任务')
            self.map_task.append_goal(goal, expected_total)
            self.cfg.map_task = self.map_task.spec

    def request_map_entry(self, sid, mode, reason):
        from .map_task import Map
        with self.lock:
            if not self.map_task or self.done:
                raise ValueError('当前没有进行中的地图任务')
            map_identity = {'sid': sid, 'mode': mode}
            if getattr(self, '_map_task_scope_fault', None) and Map.read(map_identity) != self._map_task_scope_map:
                raise ValueError('越界暂停时只能为最近观测到的越界地图提交申请')
            return self.map_task.request(map_identity, reason, recovery=bool(getattr(self, '_map_task_scope_fault', None)))

    def resolve_map_entry(self, request_id, approve):
        with self.lock:
            if not self.map_task or self.done:
                raise ValueError('当前没有进行中的地图任务')
            self.map_task.expire_recoveries(getattr(self, '_map_task_scope_map', None))
            request = self.map_task.resolve(request_id, approve, require_sync=True)
            if request.get('sync_pending'):
                self._map_task_admission_dirty = True
                self._flush_map_task_admission()
            return next(r for r in self.map_task.state['requests'] if r['id'] == request_id)

    def _flush_map_task_admission(self, *, verify_context=False):
        if getattr(self, '_map_task_admission_dirty', False):
            verification = {'verify_context': True, 'image': False, 'entities': False, 'tiles': False} if verify_context else {}
            result = self.client.call('map_task_admission', **self.map_task.admission(sync=True), **verification)
            decisions = self.map_task.confirm_decisions()
            self._map_task_admission_dirty = False
            if publish := getattr(self, 'map_decision_sink', None):
                for request in decisions:
                    publish(request)
            return result.get('obs') if verify_context else None

    def recheck_map_task(self):
        with self.lock:
            obs = self.client.call('observe', image=False, entities=False, tiles=False)['obs']
            self._commit_map_task(obs, rechecking=True)

    def _pause_map_task(self, reason):
        from .control import RunControl
        RunControl(self.run_dir).enqueue('pause', json.dumps({'pause_fault': {
            'category': 'state_verification', 'reason': reason}}, ensure_ascii=False))

    def _commit_map_task(self, obs, *, connecting=False, rechecking=False):
        try:
            self._record_map_task(obs, connecting=connecting, rechecking=rechecking)
        except (OSError, RuntimeError) as exc:
            if connecting:
                raise
            reason = f'地图事件暂未核对完成，已停止后续推进。{exc}'
            if not getattr(self, '_map_task_sync_fault', None):
                self._map_task_sync_fault = reason
                if not rechecking:
                    self._pause_map_task(reason)
        else:
            self._map_task_sync_fault = None

    def _record_map_task(self, obs, *, connecting, rechecking):
        from .map_task import Map, settled_chapter_menu
        task = self.map_task
        scope_fault = getattr(self, '_map_task_scope_fault', None)
        if task.observe(obs):
            self._map_task_admission_dirty = True
        same_slot = (obs.get('save') or {}).get('slot') == task.slot
        if scope_fault and not same_slot:
            return
        level = obs.get('level') if obs.get('scene') == 'Level' else None
        current = Map.read(level) if level and 'mode' in level else None
        if connecting and same_slot:
            task.expire_recoveries(current)
            if task.unsynced_decisions():
                self._map_task_admission_dirty = True
                self._flush_map_task_admission()
        allowed = task.allowed()
        if current is not None:
            previous = task.state.get('settling')
            normal_transit = not scope_fault and (previous == current.json() or obs.get('summitEpilogue'))
            if current not in allowed and not normal_transit:
                reason = f'游戏已切换到范围外地图 {current.sid}（mode {current.mode}），已停止后续推进'
                if connecting:
                    raise ActError(reason)
                task.expire_recoveries(current)
                self._map_task_scope_map = current
                self._map_task_scope_fault = reason
                if not scope_fault and not rechecking:
                    self._pause_map_task(reason)
                return
        if scope_fault:
            verified_context = current in allowed or settled_chapter_menu(obs) and not obs.get('saving')
            if not (rechecking and verified_context):
                return
            # The paused controller may resume only after Bridge confirms admission for the proven context.
            self._map_task_admission_dirty = True
        verified = self._flush_map_task_admission(verify_context=bool(scope_fault))
        if scope_fault:
            verified = verified or {}
            level = verified.get('level') if verified.get('scene') == 'Level' else None
            live = Map.read(level) if level and 'mode' in level else None
            if (verified.get('map_task_owner') != task.state['owner'] or
                    (verified.get('save') or {}).get('slot') != task.slot or
                    not (live in allowed or settled_chapter_menu(verified) and not verified.get('saving'))):
                return
            task.expire_recoveries()
            self._map_task_scope_fault = None
            self._map_task_scope_map = None
        if task.state['completed'] and not self.done:
            self._mark_done('地图目标达成')

    def _commit_completion(self, obs):
        if getattr(self, 'map_task', None):
            self._commit_map_task(obs)
            return
        if source := self._summit_source(obs):
            self._commit_summit_exit(obs, source)
            return
        self._note_map(obs)
        if (self._pending_complete and self.cfg.cutscene_mode == 'auto' and self._summit_followed_by_epilogue()
                and (self._ending_pending or self._ending_agent)):
            if self._ending_agent:
                self._commit_summit_menu(obs)
            return
        if self.speedrun_target_ticks is not None and not self.done and not self._in_detour():
            self._commit_timed_completion(obs)
            return
        if self.done or self._invalid_speedrun_time(obs):
            return
        if (self.cfg.cutscene_mode == 'agent' and not self._pending_complete and (obs.get('level') or {}).get('completed')
                and not self._in_detour()):
            self._pending_complete = True
            self._persist_completion_pending()
        ready = (self._agent_completion_ready(obs) if self.cfg.cutscene_mode == 'agent' else
                 not story_pending(obs) and not _automatic_loader_transition(obs))
        if self._pending_complete and ready:
            if self.cfg.cutscene_mode == 'agent':
                self._remember_agent_completion(obs)
            else:
                self.end_scene = obs.get('scene')
            self._pending_complete = False
            self._chapter_complete()
            self._persist_completion_pending()

    def _commit_timed_completion(self, obs):
        if self._ending_pending or self._ending_agent or self.chapter_finished:
            return
        if (attempt := self._timed_finish(obs)) is not None:
            if attempt != self.metrics.state.speedrun_last_attempt:
                self.metrics.update(speedrun_last_attempt=attempt)
            ticks = self._qualified_speedrun_ticks(attempt)
            if ticks is None:
                if self._pending_complete:
                    self._pending_complete = False
                    self._persist_completion_pending()
                return
            if self.cfg.cutscene_mode != 'agent':
                self._chapter_complete(timed_ticks=ticks)
                return
            if not self._pending_complete:
                self._pending_complete = True
                self._persist_completion_pending()
        # A composite act may confirm the results and enter a fresh Level in
        # one request, past the intermediate chapter menu. The original finish
        # has already been captured, so don't lose it to the new timer.
        reentered = obs.get('scene') == 'Level' and (obs.get('level') or {}).get('completed') is False
        if (self._pending_complete and (self._agent_completion_ready(obs) or reentered)
                and (obs.get('save') or {}).get('slot') == self.cfg.save_slot):
            self._remember_agent_completion(obs)
            self._pending_complete = False
            self._chapter_complete(timed_ticks=self._qualified_speedrun_ticks())
            self._persist_completion_pending()

    def _persist_completion_pending(self):
        path = self.run_dir / 'run_state.json'
        if not path.exists():return
        try:
            state = load_json(path)
            state['completion_pending'] = self._pending_complete
            write_json(path, state, indent=2)
        except (OSError, ValueError) as exc:
            print(f'[run] 未能保存待确认结算状态：{exc}', flush=True)

    @staticmethod
    def _at_chapter_menu(obs):
        menu = obs.get('menu') or {}
        return (obs.get('scene') == 'Overworld' and menu.get('current') in
                {'OuiChapterSelect','OuiChapterPanel'} and not menu.get('next'))

    @staticmethod
    def _at_chapter_select(obs):
        menu = obs.get('menu') or {}
        return GameSession._at_chapter_menu(obs) and menu.get('current') == 'OuiChapterSelect'

    def _agent_completion_ready(self, obs):
        if self._at_chapter_select(obs):
            return True
        # Alternate settlement boundaries only apply to the last whole chapter.
        at_menu = self._at_chapter_menu(obs)
        if not (self._pending_complete and (at_menu or self._at_finished_summit_credits(obs))
                and obs.get('saving') is False
                and self.cfg.play_scope == 'chapter' and self.cfg.completion_policy == 'stop'
                and self.piece is not None and self.piece.whole() and not self.chapter_queue
                and not self.chapter_finished and not self._in_detour()
                and self.cfg.save_slot is not None and (obs.get('save') or {}).get('slot') == self.cfg.save_slot):
            return False
        if not at_menu:
            return True
        menu = obs['menu']
        return (menu.get('panelSelectingMode') is True and menu.get('panelArea') == self.piece.chapter
                and menu.get('panelSide') == PANEL_SIDES[self.piece.side])

    def _at_finished_summit_credits(self, obs):
        # Summit credits end by entering the Epilogue. The entry guard can leave
        # the completed Summit session behind with its player still in Dummy.
        level = obs.get('level') or {}
        piece = self.piece
        return (piece is not None and piece.chapter == 7 and piece.side == 'A'
                and obs.get('scene') == 'Level' and level.get('sid') == 'Celeste/7-Summit'
                and level.get('side') == 'A' and level.get('room') == 'credits-summit'
                and level.get('completed') is True and level.get('inCutscene') is False
                and not level.get('skippingCutscene') and not level.get('transitioning') and not level.get('screenWipe')
                and not level.get('paused') and not story_pending(obs)
                and not story_input(obs) and not story_decision(obs)
                and (obs.get('player') or {}).get('state') == 'Dummy')

    def _remember_agent_completion(self, obs):
        self.end_scene = obs.get('scene')
        self.summit_credits_finished = self._at_finished_summit_credits(obs)

    def _summit_source(self, obs):
        piece = self.piece
        if (piece is not None and piece.chapter == 7 and piece.side == 'A' and piece.end is None
                and getattr(self.cfg, 'play_scope', 'chapter') != 'visited'
                and getattr(self.cfg, 'save_slot', None) is not None
                and (obs.get('save') or {}).get('slot') == self.cfg.save_slot):
            return summit_epilogue_source(obs)
        return None

    def _planned_epilogue(self, obs):
        return self.chapter_finished and self._at_planned_epilogue(obs)

    def _at_planned_epilogue(self, obs):
        return (self.navigation.target == Piece(8) and self.cfg.save_slot is not None
                and (obs.get('save') or {}).get('slot') == self.cfg.save_slot
                and summit_epilogue_source(obs) is not None)

    def _summit_followed_by_epilogue(self):
        return (self.piece == Piece(7) and bool(self.chapter_queue)
                and Piece.of(self.chapter_queue[0]) == Piece(8))

    def _commit_summit_menu(self, obs):
        if not (self._pending_complete and self._summit_followed_by_epilogue() and self._at_chapter_select(obs)):
            return False
        self._pending_complete = self._ending_pending = self._ending_agent = False
        self.end_scene = obs.get('scene')
        ticks = self._qualified_speedrun_ticks() if self.speedrun_target_ticks is not None else None
        self._chapter_complete(timed_ticks=ticks, ending_finished=True)
        self._persist_completion_pending()
        return True

    def _commit_summit_exit(self, obs, source):
        if self.done or self.chapter_finished or obs.get('saving') is not False:
            return
        ticks = None
        if self.speedrun_target_ticks is not None:
            attempt = self._timed_finish(obs)
            if attempt != self.metrics.state.speedrun_last_attempt:
                self.metrics.update(speedrun_last_attempt=attempt)
            ticks = self._qualified_speedrun_ticks(attempt)
        qualified = ticks is not None if self.speedrun_target_ticks is not None else not self._invalid_speedrun_time(obs)
        if self._pending_complete:
            self._pending_complete = False
            self._persist_completion_pending()
        if not qualified:
            return
        self._ending_pending = self._ending_agent = False
        terminal = not self.chapter_queue and self.cfg.completion_policy == 'stop'
        if terminal:
            self.end_scene = obs.get('scene')
            self.summit_credits_finished = True
            self.summit_epilogue_entered = True
        if not self.metrics.state.piece_done:
            self.metrics.update(chapter=source['sid'], chapter_side='A', chapter_time_ticks=source['chapterTimeTicks'],
                                chapter_time_valid=source.get('chapterTimeValid'))
            self._chapter_complete(timed_ticks=ticks, ending_finished=True)
        elif terminal:
            self._ending_pending = self._ending_agent = False
            self._mark_done('章节完成')
        elif self.navigation.complete_current():
            self._save_chapter_plan()

    def _completion_panel_note(self, obs):
        if (getattr(self, 'map_task', None) and not self.done
                and (obs.get('scene') == 'AreaComplete' or (obs.get('level') or {}).get('completed'))):
            return ('当前地图的结算由你操作，余下地图目标仍由主控核验。'
                    '可用 act 按画面确认，或用空帧推进淡出，stop_on 可用 story_input 和 controllable。')
        if (self.cfg.cutscene_mode == 'agent' and self._pending_complete and not self.done
                and self._at_chapter_menu(obs) and not self._at_chapter_select(obs)):
            if obs.get('saving'):
                return '通关已记下，等主控核验（回到选章地图后核验并写进分段成绩）；当前在章节面板，游戏仍在保存。保存结束后用 observe 核对结算状态。'
            if obs['menu'].get('panelReady') is False:
                return '通关已记下，等主控核验（回到选章地图后核验并写进分段成绩）。章节面板还在播放动画，请用 act 推进空帧，面板就绪后再返回选章地图。'
            return ('通关已记下，等主控核验：当前仍在章节面板，还没写进分段成绩。'
                    '请用 act 短按 B 返回上一层并核对菜单。回到选章地图后由主控核验，再按本次任务范围收尾或换章。')
        return None

    def _chapter_complete(self, *, timed_ticks=None, ending_finished=False) -> None:
        """当前章节通关：记下分段成绩；还有下一章就等进入下一章，否则本次运行完成。
        主控托管模式的最终章：先不结束，片尾在这次动作里走完（_finish_ending），走不完交给智能体。
        计划外地图（--allow-detour）的通关另记一条绕行成绩，不动分段成绩与计划（_detour_complete）。"""
        if getattr(self, 'map_task', None):
            return  # Only observed map-task facts can close a campaign task.
        if self._in_detour():
            if not self.done:
                self._detour_complete()
            return
        if (self.done or self.chapter_finished or self._ending_pending or self._ending_agent
                or (timed_ticks is None and (self.speedrun_target_ticks is not None or self._invalid_speedrun_time()))):
            return
        st = self.metrics.state
        values = self.goal_values()
        values["map_complete"] = True
        if self.goals.check(values):
            self.user_stopped = True
            self.chapter_queue.clear()
        if self.cfg.cutscene_mode == 'auto' and self._summit_followed_by_epilogue() and not ending_finished:
            self._ending_pending = self._pending_complete = True
            self._persist_completion_pending()
            return
        split_options = ({'side': st.chapter_side} if getattr(self.cfg, 'play_scope', 'chapter') == 'visited'
                         else {'side': self.piece.side} if self.piece is not None and self.piece.side != 'A' else {})
        self.metrics.add_split(st.chapter, timed_ticks if timed_ticks is not None else self._plan_ticks(),
                               **self._split_range(), **split_options)
        if self.cfg.cutscene_mode == 'agent' and getattr(self.cfg, 'completion_policy', 'stop') == 'continue':
            self._add_detour_note(self._registered_split_note())
        if getattr(self.cfg, 'play_scope', 'chapter') == 'visited':
            if self.user_stopped or self.goals.immediate:
                self._mark_done('目标达成')
            elif getattr(self.cfg, 'completion_policy', 'stop') == 'stop':
                self._mark_done('章节完成')
        elif self.navigation.complete_current():
            self._save_chapter_plan()
        elif getattr(self.cfg, 'completion_policy', 'stop') == 'continue' and not self.user_stopped and not self.goals.immediate:
            self._save_chapter_plan()
        elif (self.cfg.cutscene_mode != 'agent' and not self.goals.immediate and not self.user_stopped
              and not getattr(self, 'summit_credits_finished', False)):
            self._ending_pending = True     # 用户的停止目标触发时照旧立即结束，片尾由 finish_at_results 收尾
        else:
            self._mark_done("章节完成")

    def _registered_split_note(self) -> str:
        """智能体自理结算、通关后继续时：告诉它主控已核验并写进分段成绩的这一条，以及本次运行已登记的全部分段。"""
        def text(split: dict) -> str:
            ticks = int(split.get('ticks') or 0)
            label = chapter_label({'sid': split.get('chapter'), 'side': split.get('side') or 'A'})
            clock = fmt_ticks(ticks).removeprefix('0:')
            return f'{label} {clock}（{round(ticks / TICKS_PER_FRAME)} 帧）'
        splits = list(self.metrics.state.splits or [])
        if not splits:
            return '主控已核验这次通关。'
        return (f'主控已核验这次通关并写进分段成绩：{text(splits[-1])}。本次运行已登记 {len(splits)} 条：'
                + '；'.join(text(split) for split in splits) + '。')

    def _finish_ending(self) -> tuple[dict, str | None, list[str]]:
        """（调用方持有连接锁）主控托管模式的最终章刚通关：在这次动作里跳过片尾剧情、确认结算并回到选章地图，
        回到了就结束本次运行；走不完就把剩下的片尾交给智能体（开放确认、返回、暂停等按键），回到选章地图才算完成。"""
        self._ending_pending = False
        problem, playable = None, None
        try:
            self._run_ending(self.client.call("observe", image=False, entities=False, tiles=False)["obs"])
        except EndingNeedsAgent as exc:
            playable = str(exc)
        except TokenMenuBoundary:
            raise
        except RuntimeError as exc:
            problem = str(exc)
        reply = self.client.call("observe", image=True, scope="room", fields=True)
        obs, image = enrich_obs(reply["obs"]), reply.get("image")
        if self._summit_source(obs):
            self._commit_completion(obs)
            if self.done or self.chapter_finished:
                return obs, image, ['山顶片尾已原生衔接尾声，7A 成绩已登记。']
        if self._at_chapter_select(obs) or self.goals.immediate:
            self.end_scene = obs.get('scene')
            if self._commit_summit_menu(obs):
                if not self.chapter_finished and not self.done and self.speedrun_target_ticks is not None:
                    return obs, image, [self._speedrun_retry_note(obs)]
                return obs, image, ['山顶成绩已核验，接下来完成计划中的尾声。']
            self._mark_done("章节完成")
            return obs, image, ["通关后主控走完了片尾、确认了结算，已回到选章地图"]
        self._ending_agent = True
        if playable:
            print(f"[run] 最终章{playable}，交给智能体", flush=True)
            return obs, image, [f"章节已通关，章节计时已经停止；{playable}，角色可以操作，主控不代走。"
                                "请用 act 自己操作：走动、C 确认、B 返回、P 打开暂停菜单（菜单里可选跳过剧情）、方向键选择，"
                                "纯帧数等待动画；回到选章地图才算完成。"]
        print(f"[run] 最终章片尾主控没能走完（{problem}），交给智能体处理", flush=True)
        return obs, image, [f"章节已通关，章节计时已经停止；片尾主控没能自动走完（{problem or '没有回到选章地图'}）。"
                            "请观察画面后用 act 自行处理：C 确认、B 返回、P 打开暂停菜单（菜单里可选跳过剧情）、方向键选择，"
                            "纯帧数等待动画；回到选章地图才算完成，主控不再代按。"]

    # ---------------------------------------------------------------- 计划外地图（--allow-detour，见 detour.py）

    def _plan_maps(self) -> set:
        """当前这一截（换下一截途中还有下一截）的地图：{(sid, 面)}。"""
        return {(CHAPTER_SIDS.get(p.chapter), p.side) for p in (self.navigation.current, self.navigation.target)
                if p is not None}

    def _plan_map(self, sid, side) -> bool:
        """这张地图是不是计划里的：当前这一截（换下一截途中还有下一截）的章节与面（计划是 4B 时 4A 是计划外，
        反之亦然）。没有计划时一律算计划内。"""
        if getattr(self.cfg, 'play_scope', 'chapter') == 'visited':
            return True
        pieces = [p for p in (self.navigation.current, self.navigation.target) if p is not None]
        if not pieces:
            return True
        return (sid, side or 'A') in self._plan_maps()

    def _in_detour(self) -> bool:
        """正在计划外地图里（或刚从它结算回到地图、还没进入别的地图）。开关关掉后仍按实际地图结束。"""
        return self._detour is not None

    def _classifying(self) -> bool:
        """区分计划内外：开关打开着，或本次会话里打开过（关掉后地图分类不跟着变，计划章节的 B/C 面仍是计划外），
        或计划里有 B／C 面（同一章的其他面不算计划）。"""
        return detour_enabled(self.cfg) or self._detour_latched or getattr(self, '_side_plan', False)

    def off_plan(self) -> bool:
        """总结用：最后停在计划外地图，当前章节计时不计入总计时。"""
        return self._in_detour()

    def _detour_completed(self) -> bool:
        return self._detour is not None and bool(self._detour.get('completed'))

    def _add_detour_note(self, text: str) -> None:
        self._detour_notes = [*self._detour_notes, text]

    def _take_detour_notes(self) -> list[str]:
        notes, self._detour_notes = list(self._detour_notes), []
        return notes

    def _agent_menu(self, obs: dict) -> bool:
        """主控托管模式开了计划外地图（或还在计划外地图里）时，智能体在正常游玩中自己按 P 打开的暂停菜单
        （不在剧情里）：由它操作，主控不当作跳过剧情留下的菜单关掉，也不自动推进。"""
        level = obs.get('level') or {}
        return (self.cfg.cutscene_mode == 'auto' and (detour_enabled(self.cfg) or self._in_detour() or self._speedrun_menu_allowed())
                and obs.get('scene') == 'Level'
                and pause_blocks_story(obs) and not level.get('inCutscene')
                and not level.get('skippingCutscene'))

    # ---- 计划章节的计时：每段会话（返回地图后重进、重启章节、游戏重启）的章节计时累加，计划外地图不算 ----

    def _plan_ticks(self) -> int:
        """这一截的成绩计时：此前各段会话之和加当前这段（没有累加过时与原来相同，就是当前章节计时）。"""
        state = self.metrics.state
        if self._requires_single_run() and getattr(state, 'chapter_time_valid', None) is not None:
            return int(state.chapter_time_ticks)
        return int(state.chapter_time_ticks) + int(getattr(state, 'plan_banked_ticks', 0) or 0)

    def _note_plan_time(self, ticks, live: bool) -> None:
        """完整观测停在计划章节 A 面：计时倒退说明开始了新的一段会话，把上一段最后看到的计时存起来
        （这一截已经完成时不再累加，例如通关后继续时重新进入）。"""
        state = self.metrics.state
        last = int(state.plan_session_ticks or 0)
        if ticks is not None:
            ticks = int(ticks)
            if ticks < last:
                banked = 0 if state.piece_done else int(state.plan_banked_ticks or 0) + last
                self.metrics.update(plan_banked_ticks=banked, plan_session_ticks=ticks)
                print(f"[run] 计划章节开始新的一段会话：此前累计 {fmt_ticks(banked)}", flush=True)
            elif ticks > last:
                self.metrics.update(plan_session_ticks=ticks)
        self._plan_progress_ok = live

    def _plan_time_progress(self, sid, ticks) -> dict:
        """进度事件：上一次完整观测确认还在计划章节（章节＋面）的会话里时，跟上它的章节计时（离开关卡前最后几帧也算进去）。
        进度事件不带面别：sid 变了或计时倒退说明这一步里离开了这段会话，之后等完整观测再判断。"""
        if not self._plan_progress_ok or ticks is None:
            return {}
        if sid not in {map_sid for map_sid, _ in self._plan_maps()} or int(ticks) < int(self.metrics.state.plan_session_ticks or 0):
            self._plan_progress_ok = False
            return {}
        return {'plan_session_ticks': int(ticks)}

    def _note_map(self, obs) -> None:
        """按实际观测（关卡或结算画面）认出正在玩的地图：不是计划章节（章节＋面，通常是 A 面）的就是计划外地图。
        开关打开过就一直区分（关掉后也按实际地图结束绕行）；从没打开过时与原来相同，不做任何记录。"""
        if isinstance(obs, dict):
            if self._summit_source(obs):
                return
            timing = (obs.get('level') or obs.get('completion') or {}).get('chapterTimeValid')
            if type(timing) is bool and timing != getattr(self.metrics.state, 'chapter_time_valid', None):
                self.metrics.update(chapter_time_valid=timing)
        if detour_enabled(self.cfg):
            self._detour_latched = True
            if not self.metrics.state.detour_classifying:
                self.metrics.update(detour_classifying=True)
        identity = map_identity(obs) if isinstance(obs, dict) else None
        if identity is None:
            self._plan_progress_ok = False
            return
        sid, side, completed = identity
        current = self._detour
        if self._plan_map(sid, side):
            if self._classifying():
                ticks = ((obs.get('level') or {}).get('chapterTimeTicks') if obs.get('scene') == 'Level'
                         else (obs.get('completion') or {}).get('chapterTimeTicks'))
                self._note_plan_time(ticks, live=obs.get('scene') == 'Level' and not completed)
            if current is not None:
                self._detour = None
                self._detour_ending = self._detour_agent = False
                self.metrics.update(detour=None)
                print(f"[run] 回到计划章节 {chapter_name(sid)}", flush=True)
                self._add_detour_note(f'已回到计划章节{chapter_name(sid)}：继续本次任务，计划章节的计时接着此前累计；'
                                      '计划章节通关后本次任务结束。')
            return
        self._plan_progress_ok = False
        if current is not None and (current['sid'], current['side']) == (sid, side) and (completed or not current['completed']):
            return                              # 同一次进入
        if not self._classifying():
            return
        if self._pending_complete:
            # agent 模式：计划章节已通关、还没确认就一次走进了计划外地图。先按计划确认那次通关，不把它算成绕行。
            # 这一步的进度事件已把章节与章节计时换成了新地图的：成绩按计划章节与它最后看到的计时记
            self._pending_complete = False
            plan_sid = CHAPTER_SIDS.get(self.piece.chapter) if self.piece is not None else None
            self.metrics.update(chapter=plan_sid or self.metrics.state.chapter,
                                chapter_time_ticks=int(self.metrics.state.plan_session_ticks or 0))
            ticks = self._qualified_speedrun_ticks() if self.speedrun_target_ticks is not None else None
            self._chapter_complete(timed_ticks=ticks)
            self._persist_completion_pending()
            if self.done:
                return
        self._detour = {'sid': sid, 'side': side, 'completed': completed}
        self._detour_agent = False
        # 第一次看到就已通关（续跑停在计划外地图的片尾或结算）：照常走完收尾，不补记成绩
        self._detour_ending = completed and self.cfg.cutscene_mode != 'agent'
        self.metrics.update(detour={'chapter': sid, 'side': side, **({'completed': True} if completed else {})})
        print(f"[run] 进入计划外地图 {map_label(sid, side)}", flush=True)
        self._add_detour_note(f'已进入计划外地图{map_label(sid, side)}：这里的通关不完成计划、不计入分段成绩与总计时；'
                              '计划章节仍是本次任务。')

    def _detour_complete(self) -> None:
        """计划外地图通关：另记一条绕行成绩（metrics.detours），不动分段成绩、总计时、piece_done 与章节队列，
        不结束本次试玩。主控托管模式在这次动作里照常跳过片尾、确认结算（_finish_detour）。"""
        detour = self._detour
        if not detour['completed']:
            detour['completed'] = True
            record = self.metrics.add_detour(detour['sid'], detour['side'], self.metrics.state.chapter_time_ticks)
            self.metrics.update(detour={'chapter': detour['sid'], 'side': detour['side'], 'completed': True})
            label = map_label(detour['sid'], detour['side'])
            print(f"[run] 计划外地图 {label} 通关：章节计时 {fmt_ticks(record['ticks'])}（不计入分段成绩与总计时）", flush=True)
            self._add_detour_note(f'计划外地图{label}已通关（章节计时 {fmt_ticks(record["ticks"])}）：不计入本次计划、分段成绩与总计时，'
                                  '本次任务没有结束。' + ('结算与返回选章由你用 act 操作，主控不代按。'
                                                 if self.cfg.cutscene_mode == 'agent' else ''))
        if self.cfg.cutscene_mode != 'agent' and not self._detour_agent:
            self._detour_ending = True

    def _finish_detour(self) -> tuple[dict, str | None, list[str]]:
        """（调用方持有连接锁）主控托管模式下计划外地图刚通关：与最终章相同，跳过片尾剧情、确认结算，回到选章地图后
        交给智能体；不结束本次运行、不选章节。走不完时交给智能体（开放确认、返回、暂停等按键）。"""
        self._detour_ending = False
        problem = None
        try:
            self._run_ending(self.client.call("observe", image=False, entities=False, tiles=False)["obs"], final=False)
        except TokenMenuBoundary:
            raise
        except RuntimeError as exc:
            problem = str(exc)
        reply = self.client.call("observe", image=True, scope="room", fields=True)
        obs, image = enrich_obs(reply["obs"]), reply.get("image")
        self._note_map(obs)
        if self.goals.immediate:
            return obs, image, []
        if self._at_chapter_menu(obs):
            return obs, image, ['计划外地图的片尾与结算已按 主控托管模式由主控跳过、确认，已回到选章地图；'
                                '本次计划尚未完成，接下来选哪张地图由你用 act 操作，主控不代选。']
        self._detour_agent = True
        print(f"[run] 计划外地图的片尾主控没能走完（{problem}），交给智能体处理", flush=True)
        return obs, image, [f"计划外地图已通关；片尾或结算主控没能自动走完（{problem or '没有回到选章地图'}）。"
                            "请观察画面后用 act 自行处理：C 确认、B 返回、P 打开暂停菜单（菜单里可选跳过剧情）、方向键选择，"
                            "纯帧数等待动画；回到选章地图后自行选择下一张地图，主控不再代按。"]

    def finish_at_results(self) -> None:
        """最终章走完片尾，展示并确认结算，停在选章地图，不进入下一章。"""
        if not self.done or self.done_reason != "章节完成" or self.chapter_queue:
            return
        if getattr(self, 'summit_credits_finished', False):
            return
        if self.cfg.cutscene_mode == 'agent':
            # Cleanup observes the outcome; it never supplies the agent's missing
            # heart/results/menu inputs, including after an interrupted ending.
            if self.end_scene != 'Overworld':
                raise RuntimeError('智能体尚未自行返回选章地图，主控不会代按结算')
            return
        with self.lock:
            if self.goals.immediate:
                return
            self._run_ending(self.client.call("observe", image=False, entities=False, tiles=False)["obs"])

    def _run_ending(self, obs: dict, *, final: bool = True) -> None:
        if not getattr(self.cfg, 'token_drift', False):
            return self._run_ending_steps(obs, final=final)
        started = time.monotonic()
        before = self.metrics.state.auto_game_s
        try:
            return self._run_ending_steps(obs, final=final)
        except TokenMenuBoundary:
            self.metrics.add(auto_game_s=max(0, time.monotonic()-started-(self.metrics.state.auto_game_s-before)))
            raise

    def _run_ending_steps(self, obs: dict, *, final: bool = True) -> None:
        """（调用方持有连接锁）最终章通关后走完片尾：剧情能跳过就用暂停菜单跳过，对白和等确认的界面按确认，
        展示并确认结算，停在选章地图。走不完抛 RuntimeError。
        final=False：计划外地图通关后的同一套 auto 收尾（_finish_detour）：不记 end_scene，回到选章地图就交回，
        不在地图上停留。"""
        started = time.monotonic()
        results_shown = False
        skip_tries = menu_closes = 0
        last_sig, unchanged = None, 0        # 片尾画面连续没有变化的次数（每次 30 帧）
        what = "最终章" if final else "计划外地图"
        # 刚通关的地图：片尾之后游戏自己进了另一张地图、角色已可操作（例如首次通关 7A 后进入终章，要走到小屋），
        # 这段是游玩不是片尾，立即交给智能体，不再空推等"画面没有变化"超时
        finished_sid = ((obs.get('level') or {}).get('sid')
                        or (CHAPTER_SIDS.get(self.piece.chapter) if self.piece is not None else None))

        def log_step(inputs, result):
            self._log_frames(result, expand_inputs(inputs, 10000, LETTERS), f"({what}结算)", auto=True)
            self.metrics.add(frames_auto=result["consumed"])

        for _ in range(600):
            scene = obs.get('scene')
            if obs.get('pauseHint'):
                raise RuntimeError('地图提示仍打开，请先阅读并用确认键处理，再继续结算。')
            if final:
                self.end_scene = scene
                if self._summit_source(obs) and obs.get('saving') is False:
                    self.metrics.add(auto_game_s=time.monotonic() - started)
                    return
            if self.goals.immediate:
                return
            if scene == 'Overworld':
                menu=obs.get('menu') or {}
                if menu.get('current') == 'OuiChapterSelect' and not menu.get('next'):
                    if not final:
                        self.metrics.add(auto_game_s=time.monotonic() - started)
                        print('[run] 计划外地图的结算已确认，停在选章地图交给智能体', flush=True)
                        return
                    self._before_advance()
                    reply=self.client.call('step',inputs=['60'],stop_on=[],speed=1,
                                           image=False,entities=False,tiles=False)
                    self._log_frames(reply['result'],expand_inputs(['60'],10000,LETTERS),'(选章地图停留)',auto=True)
                    self.metrics.add(frames_auto=reply['result']['consumed'])
                    self.end_scene=reply['obs'].get('scene')
                    self.metrics.add(auto_game_s=time.monotonic() - started)
                    print('[run] 章节结算已确认，停在选章地图，不进入下一章',flush=True)
                    return
                if menu.get('current') == 'OuiChapterPanel' and not menu.get('next'):
                    inputs = ['20'] if menu.get('panelReady') is False else ['1,B', '29']
                else:
                    inputs = ['10']
            if obs.get("scene") == "AreaComplete":
                # 先展示结算，再确认；确认只在AreaComplete内发送，地图中绝不按确认。
                inputs=['120'] if not results_shown else ['1,C','29']
                results_shown=True
            elif scene != 'Overworld':
                if scene not in {'Level','LevelExit','OverworldLoader'}:
                    raise RuntimeError(f"{what}结算出现意外场景：{scene}")
                level=obs.get('level') or {}
                if (level.get('paused') or obs.get('pauseMenu')) and menu_closes < 3:
                    menu_closes += 1                 # 跳过剧情留下的暂停菜单：关掉后接着推进
                    inputs = ['1,B', '20']
                else:
                    if cutscene_skippable(obs) and skip_tries < 3:
                        skip_tries += 1
                        self._before_advance()
                        skipped, obs, used, reason = skip_by_pause_menu(self.client, on_step=log_step)
                        if skipped:
                            continue
                        if reason == "no_skip":
                            skip_tries = 3           # 这段片尾不能跳过：按正常速度播放
                        elif reason == "no_pause" and not used:
                            skip_tries -= 1          # 这一刻游戏不让暂停（淡入淡出等），没按键：不算一次尝试
                        elif reason != "no_pause":
                            continue
                        level = obs.get('level') or {}
                    if (scene == 'Level' and finished_sid and level.get('sid') not in (None, finished_sid)
                            and self._settled(obs) and not level.get('dialogOpen')):
                        self.metrics.add(auto_game_s=time.monotonic() - started)
                        raise EndingNeedsAgent(f"片尾之后进入了需要操作的关卡（{chapter_name(level.get('sid'))}）")
                    inputs=['1,C','29'] if (level.get('dialogWaiting') or awaiting_confirm(obs, ending=True)
                                            or story_input(obs) == 'postcard') else ['30']
                    sig = (obs.get('scene'), level.get('room'), level.get('inCutscene'), level.get('dialogOpen'),
                           level.get('dialogWaiting'), level.get('frozen'), level.get('paused'), obs.get('storyInput'))
                    unchanged = unchanged + 1 if sig == last_sig else 0
                    last_sig = sig
                    if unchanged >= ENDING_STUCK_STEPS:
                        raise RuntimeError(f"片尾画面约 {ENDING_STUCK_STEPS // 2} 秒没有变化，已停止自动推进")
            self._before_advance()
            reply = self.client.call("step", inputs=inputs, stop_on=[], speed=self._advance_speed(self.cfg.auto_speed),
                                     image=False, entities=False, tiles=False)
            log_step(inputs, reply["result"])
            obs = reply["obs"]
        raise RuntimeError("最终章节片尾尚未返回选章地图，已停止自动推进" if final
                           else "计划外地图的片尾尚未返回选章地图，已停止自动推进")

    # ---------------------------------------------------------------- 按段通关：一截的终点与换到下一截

    def _end_room(self) -> str | None:
        """当前这一截终点检查点的房间（进入它即完成这一截）；到章节通关为止时为 None。"""
        piece = self.piece
        if piece is None or piece.end is None:
            return None
        return checkpoint_room(self._table, piece.chapter, piece.end)

    def _stop_rooms(self) -> dict:
        """推进时让桥接在进入终点检查点的房间那一帧停下（桥接 1.0.6 起的 stop_rooms；旧桥接忽略，靠进度事件停下）。"""
        room = self._end_room()
        # 在计划外地图里也照常发：桥接只按房间名停下，同名房间在计划外地图里只是提前停一步（_note_room 按完整观测
        # 判断不算终点，进度事件在离开计划会话后不再判断，见 _on_progress）；这样一次动作里从计划外地图回到计划章节、
        # 经过终点房间时不会错过
        return {"stop_rooms": [room]} if room and not self.chapter_finished and not self.done else {}

    def _note_obs_room(self, obs: dict) -> None:
        level = obs.get("level") or {}
        self._note_room(level.get("sid"), level.get("room"), level.get("chapterTimeTicks"))

    def _note_room(self, sid, room, ticks=None) -> bool:
        """换房间时：更新当前所在的段；进入这一截终点检查点的房间时完成这一截（返回 True）。"""
        piece = self.piece
        if (piece is None or room is None or self.done or self.chapter_finished or sid != CHAPTER_SIDS.get(piece.chapter)
                or self._in_detour()       # 计划外地图（包括计划章节的 B/C 面）的房间不推进计划的段
                or piece.side != 'A'):     # B／C 面的计划段整章游玩：检查点表只有 A 面，不按房间推进段
            return False
        points = self._table.get(piece.chapter) or []
        stop = piece.end if piece.end is not None else len(points)
        for k in range(self.segment_index + 1, min(stop, len(points))):
            if str(points[k].get("level")) == str(room):
                self.segment_index = k
                self._save_chapter_plan()
                break
        end_room = self._end_room()
        if end_room is None or str(room) != end_room:
            return False
        if ticks is not None:
            self.metrics.update(chapter_time_ticks=ticks)
        self._piece_complete()
        return True

    def _split_range(self) -> dict:
        """分段成绩里这一截的范围（整章不写）。"""
        piece = self.piece
        if piece is None or piece.whole():
            return {}
        return {"start": piece.start, "end": piece.end}

    def _piece_complete(self) -> None:
        """这一截在终点检查点结束：记下分段成绩；还有下一截就等着换过去，否则本次运行完成。"""
        st = self.metrics.state
        ticks = self._plan_ticks()
        self.metrics.add_split(st.chapter, ticks, **self._split_range())
        print(f"[run] {piece_label(self.piece, self._table)}完成：章节计时 {fmt_ticks(ticks)}", flush=True)
        if self.navigation.complete_current():
            self._save_chapter_plan()
        else:
            self._mark_done("分段完成")

    def _cancel_bridge_step(self) -> bool:
        return (self.goals.immediate
                or bool(self._map_motion_block())
                or (self.goals.stop_motion.is_set() and self.done_reason != "章节完成")
                or (not self._checkpoint_cleanup and self.done_reason != "章节完成"
                    and getattr(self, 'wall_budget_expired', lambda: False)())
                or (self._token_advancing and (self._token_cancel.is_set() or not self.token_guard())))

    def finish_at_checkpoint(self) -> None:
        """最后一截在检查点结束（不是章节结尾）：用暂停菜单返回地图，不让游戏在关卡里无人看管地继续运行。"""
        if not self.done or self.done_reason != "分段完成" or self.chapter_queue:
            return
        if self.cfg.cutscene_mode == 'agent':
            # Reaching a user-selected checkpoint is itself the stopping target.
            # Do not add an unrequested pause/menu navigation during cleanup.
            self.end_scene = (self.last_obs or {}).get('scene')
            return
        with self.lock:
            if self.goals.immediate:
                return
            self._before_advance()
            started = time.monotonic()
            obs = self.client.call("observe", image=False, entities=False, tiles=False)["obs"]
            self._checkpoint_cleanup = True
            try:
                for _ in range(20):            # 换房间的转场走完再打开暂停菜单
                    if obs.get("scene") != "Level" or obs.get("controllable") or (obs.get("level") or {}).get("canPause"):
                        break
                    obs = self.client.call("step", inputs=["6"], stop_on=["controllable"], speed=1,
                                           image=False, entities=False, tiles=False)["obs"]
                if obs.get("scene") == "Level":
                    obs = leave_level_by_pause_menu(self.client)
            finally:
                self._checkpoint_cleanup = False
            self.end_scene = obs.get("scene")
            self.metrics.add(auto_game_s=time.monotonic() - started)
            print(f"[run] 本次的最后一截已完成，已用暂停菜单返回地图（{self.end_scene}）", flush=True)

    def _enter_next_chapter(self, previous_obs=None) -> tuple[dict, str | None, list[str]]:
        """（调用方持有连接锁）换到计划里的下一截，停在可操作的第一帧：上一截在章节结尾结束时走完结算画面、
        回到地图再进入下一章（下一截从章节开头开始时走菜单，否则在地图上直接进入它的起点检查点）；
        上一截在检查点结束时，下一截在别的章节的开头就用暂停菜单返回地图再走菜单，否则直接传送到它的起点检查点。"""
        if previous_obs and self._planned_epilogue(previous_obs):
            if previous_obs.get('scene') == 'LevelEnter' and self.cfg.cutscene_mode != 'agent':
                self._before_advance()
                reply = self.client.call('step', inputs=['120'], stop_on=['controllable', 'story_input', 'story_decision'], speed=1,
                                         image=False, entities=False, tiles=False)
                result = reply['result']
                self._log_frames(result, [''] * 120, '(尾声原生载入)', auto=True)
                self.metrics.add(frames_auto=result['consumed'])
            return self._observe_next_chapter(previous_obs)
        if self.cfg.cutscene_mode == 'agent':
            return self._observe_next_chapter(previous_obs)
        from enter_save import enter_save  # noqa: WPS433（tools 目录已在 sys.path 里）

        split = (self.metrics.state.splits or [])[-1]
        previous = self.piece
        piece = Piece.of(self.chapter_queue[0])
        self._before_advance()
        self.metrics.update(status="auto", thought="", formal_thought="", formal_thought_wall=0.0)
        t0 = time.monotonic()
        enter_save(self.client, self.cfg.save, chapter=piece.chapter, checkpoint=piece.start, menu_speed=1,
                   save_slot=self.cfg.save_slot, cutscene_mode=self.cfg.cutscene_mode,
                   should_stop=self.goals.stop_motion.is_set,
                   # 计划里有 B／C 面时明确给出面：菜单宏在面板里选面、从开头进入，进入后核对面（只有 A 面的计划与原来相同）
                   **({'side': piece.side} if getattr(self, '_side_plan', False) else {}))  # 正常速度，录像里不快进
        self.metrics.add(auto_game_s=time.monotonic() - t0)
        reply = self.client.call("observe", image=True, scope="room", fields=True)
        obs, image = enrich_obs(reply["obs"]), reply.get("image")
        if not self._confirm_next_entry(obs):
            if self.goals.stop_motion.is_set():
                return obs, image, ["用户停止了自动换图，游戏保持在当前帧。"]
            raise ActError('自动换图尚未进入目标章节，保留当前计划以便续跑')
        table = self._table
        done = piece_label(previous, table) if previous is not None else chapter_name(split["chapter"])
        if previous is None and split.get("side") not in (None, "A"):
            done += " " + split["side"] + " 面"
        how = ("系统已自动走完结算画面并进入" if previous is None or previous.end is None else "系统已把你送到")
        note = (f"【{done}完成】章节计时 {fmt_ticks(split['ticks'])}，死亡 {split['deaths']} 次。"
                f"{how}{self._piece_place(piece)}（新的计时从 0 开始），下面是这一截的第一个房间；继续游玩。"
                f"{self._piece_goal(piece)}")
        remaining = "、".join(piece_label(p, table) for p in self.chapter_queue)
        note += f"之后还有：{remaining}。" if remaining else "这是本次的最后一截。"
        return obs, image, [note]

    def _observe_next_chapter(self, previous_obs=None):
        """Agent owns menu navigation; only commit the configured next piece once observed."""
        reply = self.client.call('observe', image=True, scope='room', fields=True)
        obs, image = enrich_obs(reply['obs']), reply.get('image')
        if previous_obs and previous_obs.get('storyPlayback'):
            obs['storyPlayback'] = previous_obs['storyPlayback']
        piece = self.navigation.target
        if not self._confirm_next_entry(obs, require_departure=True):
            if self._planned_epilogue(obs):
                return obs, image, ['山顶已完成，游戏正在原生载入计划中的尾声。请用 observe 核对。']
            if getattr(self, 'travel_tool', False):
                return obs, image, [f'上一段已完成。接下来请用 travel 进入{self._piece_place(piece)}，由主控代为换图。']
            if getattr(self, '_target_switch_pending', False):
                return obs, image, [f'目标已切换为{self._piece_place(piece)}：请自行通过菜单进入；主控不会代按或传送。']
            return obs, image, [f'上一段已完成。接下来请自行通过菜单进入{self._piece_place(piece)}；主控不会代按、跳过结算或传送。']
        return obs, image, [f'已确认你进入{self._piece_place(piece)}。{self._piece_goal(piece)}']

    def _confirm_next_entry(self, obs, *, require_departure=False):
        """All navigation paths publish metrics/persistence after the same commit."""
        target = self.navigation.target
        want = target.side if target is not None else 'A'
        if (obs.get('scene') == 'Level' and ((obs.get('level') or {}).get('side') or 'A') != want
                and (self._classifying() or want != 'A')):
            return False     # 下一截是 4A 时 4B 是计划外地图（开了计划外地图或计划里有 B／C 面），反之亦然，都不算进入下一截
        piece = self.navigation.confirm_entry(obs, self._table, require_departure=require_departure)
        if piece is None:
            return False
        self._target_switch_pending = False
        if getattr(self.cfg, 'speedrun_summit_epilogue', False) and piece == Piece(8):
            self.speedrun_target_ticks = None
        level = obs['level']
        self.start_sid = level['sid']
        if self._classifying() or self.metrics.state.plan_banked_ticks:
            # 新的一截从这段会话开始累计计划章节的计时
            self.metrics.update(plan_banked_ticks=0, plan_session_ticks=int(level.get('chapterTimeTicks') or 0))
            self._plan_progress_ok = True
        self.metrics.update(chapter=level['sid'], room=level.get('room', ''), piece_done=False,
                            chapter_side=level.get('side', self.metrics.state.chapter_side),
                            chapter_time_ticks=level.get('chapterTimeTicks', 0),
                            formal_thought="", formal_thought_wall=0.0)   # 新的一段：上一章最后的正式思考不留在 HUD 上
        self._save_chapter_plan()
        return True

    def _piece_place(self, piece: Piece) -> str:
        if piece.start == 0:
            return chapter_name_by_id(piece.chapter, piece.side)
        room = checkpoint_room(self._table, piece.chapter, piece.start)
        return (f"{chapter_name_by_id(piece.chapter)}的检查点"
                f"“{checkpoint_name(self._table, piece.chapter, piece.start)}”（房间 {room}）")

    def _piece_goal(self, piece: Piece) -> str:
        """告诉智能体这一截到哪里为止。"""
        if piece.end is None:
            return "这一截到章节通关为止。"
        room = checkpoint_room(self._table, piece.chapter, piece.end)
        return (f"这一截的终点是检查点“{checkpoint_name(self._table, piece.chapter, piece.end)}”："
                f"进入房间 {room} 即完成。")

    # ---------------------------------------------------------------- 运行中调整要通关的范围（控制台）

    def current_chapter_id(self) -> int | None:
        if self.piece is not None:
            return self.piece.chapter
        sid = self.metrics.state.chapter or getattr(self, "start_sid", None)
        return next((i for i, s in CHAPTER_SIDS.items() if s == sid), None)

    def _current_segment(self) -> tuple | None:
        chapter = self.current_chapter_id()
        if chapter is not None and self.piece is not None and self.piece.side != 'A':
            return (chapter, 0, self.piece.side)       # B／C 面整章：写成 (章节, 0, 面)
        return None if chapter is None else (chapter, self.segment_index)

    def _rest_of_piece(self) -> list[tuple[int, int]]:
        """当前这一截里、当前所在段之后的段（它们之后会连续游玩，也能在控制台取消）。"""
        piece = self.piece
        if piece is None or self.chapter_finished:
            return []
        return [s for s in piece.segments(self._table) if s[1] > self.segment_index]

    def chapter_plan(self) -> dict:
        """控制台显示用：已完成、正在玩与之后要玩的段（[章节, 段]），以及章节编号的简表（兼容旧页面）。"""
        if getattr(self, 'map_task', None):
            return {'play_scope': 'map_task', 'map_task': self.map_task.status(), 'remaining': [], 'completed': []}
        table = self._table
        done = [list(s) for split in (self.metrics.state.splits or []) for s in split_segments(split, table)]
        queue = [list(s) for s in self._rest_of_piece() + segments_of(self.chapter_queue, table)]
        current = self._current_segment()
        ids = {s: i for i, s in CHAPTER_SIDS.items()}
        detour = self._detour
        return {"play_scope": self.cfg.play_scope, "visited_maps": getattr(self.cfg, 'visited_maps', None),
                "completion_policy": getattr(self.cfg, 'completion_policy', 'stop'),
                "allow_detour": detour_enabled(self.cfg),
                "detour": None if detour is None else {'chapter': detour['sid'], 'side': detour['side'],
                                                       'completed': detour['completed']},
                "done": [i for i in (ids.get(sp.get("chapter")) for sp in (self.metrics.state.splits or [])) if i is not None],
                "current": self.current_chapter_id(), "queue": chapters_of(self.chapter_queue),
                "segments": {"done": done, "current": None if current is None or self.chapter_finished else list(current),
                             "queue": queue},
                "switching": bool(self.chapter_finished), "editable": self.cfg.play_scope != 'visited'
                and self.speedrun_target_ticks is None and not self.done and not self.chapter_finished}

    def set_chapter_queue(self, queue: list[int]) -> str:
        """（兼容旧控制台）当前章节之后要依次通关的整章；当前这一截不变。"""
        if not isinstance(queue, list) or any(type(c) is not int or c not in CHAPTER_SIDS for c in queue) \
                or len(set(queue)) != len(queue):
            raise ValueError("章节须为不重复的章节编号")
        current = self.current_chapter_id()
        if current is not None and any(c <= current for c in queue):
            raise ValueError(f"只能选{chapter_name_by_id(current)}之后的章节（按官方顺序依次通关）")
        table = self._table
        rest = self._rest_of_piece()
        return self.set_plan(rest + [s for c in sorted(queue) for s in Piece(c).segments(table)])

    def set_plan(self, segments) -> str:
        """运行中改之后要玩的段（[章节, 段] 的列表，按官方顺序；空 = 当前这一段完成后结束）。返回告诉智能体的说明。
        只能选当前所在段之后的段；和当前这一截紧接着的段并进这一截连续游玩，其余的分成截排进队列。"""
        if self.cfg.play_scope == 'visited':
            raise ValueError('自由探索不使用顺序通关计划；请在许可地图内自行导航，停止条件由目标单独设置')
        if self.speedrun_target_ticks is not None:
            raise ValueError('本次速通时间目标绑定当前整章地图，不能在试玩中改写章节计划')
        table = self._table
        segments = validate_segments(segments, table) if segments else []
        with self.lock:
            if self.done:
                raise ValueError("本次试玩已结束，不能再改")
            if self.chapter_finished:
                raise ValueError("正在换到下一截，稍后再改")
            current = self._current_segment()
            if current is None or self.piece is None:
                raise ValueError("还不知道当前位置，稍后再改")
            if any(segment_key(s) <= segment_key(current) for s in segments):
                where = (piece_label(self.piece, table) if len(current) > 2
                         else f"{chapter_name_by_id(current[0])}第 {current[1]} 段")
                raise ValueError(f"只能选当前所在段（{where}）之后的段")
            rest = set(segments)
            piece = self.piece
            if piece.side != 'A':
                new_current = piece                # B／C 面整章游玩：当前这一截不变，选中的段都排进队列
            else:
                chapter, k = current
                end = k + 1
                while (chapter, end) in rest:          # 紧接着当前段的段：并进当前这一截
                    rest.discard((chapter, end))
                    end += 1
                count = len(table.get(chapter) or []) or 1
                new_current = Piece(piece.chapter, piece.start, None if end >= count else end)
            new_queue = pieces_of(sorted(rest, key=segment_key), table)
            if getattr(self.cfg, 'completion_policy', 'stop') == 'continue' and any(not p.whole() for p in [new_current, *new_queue]):
                raise ValueError('通关后继续目前支持整章范围，不能改为部分章节计划；原计划未改变')
            self.navigation.replace_future(new_current, new_queue)
            self._save_chapter_plan()
        table_label = "、".join(piece_label(p, table) for p in self.chapter_queue)
        goal = self._piece_goal(self.piece)
        print(f"[run] 用户调整了要通关的范围：当前这一截 {piece_label(self.piece, table)}；之后 {table_label or '无'}", flush=True)
        if self.chapter_queue:
            return (f"用户调整了本次要通关的范围。{goal}之后依次是：{table_label}，不要自行进入其他章节"
                    + ("（计划外地图仍可按“计划外地图”一节绕行）。" if detour_enabled(self.cfg) else "。"))
        if getattr(self.cfg, 'completion_policy', 'stop') == 'continue':
            return f'用户调整了本次要通关的范围。{goal}计划完成后仍可在当前许可地图继续探索，直到独立停止目标触发或用户停止。'
        return f"用户调整了本次要通关的范围。{goal}这是本次的最后一截，完成后本次运行结束。"

    def _save_chapter_plan(self) -> None:
        """把当前计划写进 run_state.json：plan_pieces（已完成的各截 + 当前这一截 + 队列，续跑按已完成的截数接着走）、
        all_chapters（涉及的章节）与 piece_pending（这一截已完成、还没换到下一截）。"""
        path = self.run_dir / "run_state.json"
        try:
            state = load_json(path)
        except (OSError, ValueError):
            return
        done = []
        ids = {s: i for i, s in CHAPTER_SIDS.items()}
        for split in self.metrics.state.splits or []:
            chapter = ids.get(split.get("chapter"))
            if chapter is not None:
                done.append(Piece(chapter, int(split.get("from") or 0), split.get("to"), split.get("side") or "A"))
        current = [] if self.chapter_finished or self.piece is None else [self.piece]
        pieces = done + current + [Piece.of(p) for p in self.chapter_queue]
        # A 面写成 [章节, 起, 止]（与原来相同），B／C 面另加面
        state["plan_pieces"] = [p.row() for p in pieces]
        state['navigation_remaining'] = [p.row() for p in current + [Piece.of(p) for p in self.chapter_queue]]
        state["all_chapters"] = chapters_of(pieces)
        state["piece_pending"] = bool(self.chapter_finished)
        state["segment_index"] = None if self.chapter_finished else self.segment_index
        write_json(path, state, indent=2)

    def _mark_done(self, reason: str) -> None:
        if not self.done:
            self.done = True
            self.done_reason = reason
            self.metrics.update(status="done")

    def _log_frames(self, result: dict, frames: list[str], thought: str, auto: bool, input_format: str = 'celeste_ai') -> None:
        traj = result.get("trajectory") or []
        for i, row in enumerate(traj):
            rec = {"f": row[0], "keys": frames[i] if i < len(frames) else "", "auto": auto,
                   "thought": thought, "decision": self.decision_index, "input_format":input_format}
            if len(row) >= 8 and row[1] is not None:
                rec.update(x=row[1], y=row[2], vx=row[3], vy=row[4], st=row[5], dash=row[6], gnd=row[7])
            self._frames_log.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._frames_log.flush()

    def _update_metrics_from_obs(self, obs: dict) -> None:
        self._note_first_goal_entry(obs)
        self._goal_progress = {}
        if self._summit_source(obs):
            return
        level = obs.get("level") or {}
        player = obs.get("player") or {}
        # 通关后继续（自由探索，或整章／顺序范围的计划已全部完成）：重新进入未通关的关卡就是新的一次游玩，
        # 当前计时重新计入总计时；再次通关时只按这次的成绩记一条。换到计划里下一截的途中（chapter_finished）
        # 由 _confirm_next_entry 负责清除，不在这里清。
        continuing = ((self.cfg.play_scope == 'visited'
                       or getattr(self.cfg, 'completion_policy', 'stop') == 'continue') and not self.chapter_finished
                      and not self._in_detour())   # 进入计划外地图不是重新游玩计划章节
        if continuing and self.metrics.state.piece_done and obs.get('scene') == 'Level' and not level.get('completed'):
            self.metrics.update(piece_done=False)
        if self.sim_energy:
            if level.get("sid") and level.get("room") is not None and not player.get("dead"):
                self.sim_energy.reward(room=f"{level['sid']}:{level.get('mode', level.get('side', 0))}:{level['room']}")
            self.metrics.update(sim_energy=self.sim_energy.snapshot())
        if (level.get("sid"), level.get("room")) != (self.metrics.state.chapter, self.metrics.state.room):
            self.metrics.update(sim_best_frames=0)   # HUD 的"推演最快"只看当前房间
            self.room_entry_frame = obs.get("frame")   # 进入这个房间的那一帧（推演最速从这里算起）
        self.metrics.update(
            chapter=level.get("sid", self.metrics.state.chapter),
            chapter_side=level.get("side",self.metrics.state.chapter_side),
            room=level.get("room", self.metrics.state.room),
            chapter_time_ticks=level.get("chapterTimeTicks", self.metrics.state.chapter_time_ticks),
            dashes=player.get("dashes", 0),
            max_dashes=player.get("maxDashes", 0),
        )
