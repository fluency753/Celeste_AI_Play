"""游玩模式：速通模式与探索模式二选一，直播模式可以和任一个叠加。

- 速通模式（speedrun）：以最短的章节计时通关。共享操作资料与 kb/speedrun，可选预置模拟器（--sim / --no-sim）。
- 探索模式（explore）：新手探索、学习并完成指定章节。共享操作资料与 kb/explore，不开放模拟器文件，
  可选有额度的短路线预测（--sim-assist）。
- 直播模式（--live）：观众实时观看。HUD 默认是网页形式（可交互的直播版），解说计时 10 秒，可以按用户要求退出关卡；
  速通 + 直播不改变速通目标，探索 + 直播另加探索的直播节奏。不开直播时 HUD 默认以 MOD 形式显示在游戏画面里。

智能体在所有模式下都有 narrate（思考期间更新 HUD），提示词按 模式 × 直播 严格分版本（见 prompting.py）。
"""
from __future__ import annotations

SPEEDRUN = "speedrun"
EXPLORE = "explore"
MODES = (SPEEDRUN, EXPLORE)
MODE_NAMES = {SPEEDRUN: "速通模式", EXPLORE: "探索模式"}

# 旧参数 --knowledge 的取值与模式一一对应（full = 速通的完整知识库）
KNOWLEDGE_OF_MODE = {SPEEDRUN: "full", EXPLORE: "explore"}
MODE_OF_KNOWLEDGE = {v: k for k, v in KNOWLEDGE_OF_MODE.items()}


def mode_of(cfg) -> str:
    return getattr(cfg, "mode", None) or MODE_OF_KNOWLEDGE.get(getattr(cfg, "knowledge_profile", "full"), SPEEDRUN)


def is_explore(cfg) -> bool:
    return mode_of(cfg) == EXPLORE


COLLISION_IMAGE_MODES = ("always", "room", "off")


def collision_image_mode(cfg) -> str:
    """工具结果里什么时候附碰撞图（--collision-image）：默认只在进新房间与 observe 时附，
    同房间的图仍写进工作区，需要时自己读。"""
    mode = getattr(cfg, "collision_image", None)
    if mode in COLLISION_IMAGE_MODES:
        return mode
    return "room"


def act_frame_min(cfg) -> int:
    """单次 act 最少推进的帧数（可调参数 min_frames_per_act，默认 1；不超过本模式的上限）。"""
    return max(1, min(int(getattr(cfg, "min_frames_per_act", 1)), act_frame_cap(cfg)))


def act_frame_cap(cfg) -> int:
    """单次 act 最多推进的帧数：探索模式用 explore_act_frames（默认 600），速通模式用 max_frames_per_act（默认 600）。"""
    if is_explore(cfg):
        return int(getattr(cfg, "explore_act_frames", 600))
    return int(getattr(cfg, "max_frames_per_act", 600))


def has_cutscene_tool(cfg) -> bool:
    """剧情工具：探索模式、直播模式（用户可在 HUD 切换剧情处理方式），或明确 --cutscene-mode agent 时开放。"""
    return is_explore(cfg) or bool(getattr(cfg, "live", False)) or getattr(cfg, "cutscene_mode", "auto") == "agent"


def practice_savestate_offered(cfg) -> bool:
    """练习存读档（Speedrun Tool 的存读档，经桥接调用）：限时速通在开录前提供；不设时间目标的速通整趟都是练习，
    单章或顺序试玩、允许重启章节时也提供（读档放弃当前的有效尝试，与 goto_room 同一项权限；速通模式固定允许）。
    探索模式与已到访地图自由进出不提供。"""
    if getattr(cfg, 'speedrun_record_on_demand', False):
        return True
    if is_explore(cfg) or getattr(cfg, 'play_scope', 'chapter') in ('visited', 'map_task'):
        return False
    from .action_policy import permissions_for
    return bool(permissions_for(cfg).restart_chapter)


def game_tools(cfg) -> list[str]:
    """本次运行注册给智能体的游戏工具（不带前缀）。"""
    tools = ["observe", "act", "narrate", "set_effort", "stop_run"]
    tools.append('request_map_entry' if getattr(cfg, 'map_task', None) else 'finish_goal')
    if getattr(cfg, 'speedrun_record_on_demand', False):
        tools.extend(['start_speedrun_recording', 'practice_savestate'])
    elif practice_savestate_offered(cfg):
        tools.append('practice_savestate')      # 不设时间目标的速通：整趟都是练习，同样可以存读档
    if getattr(cfg, "live", False):
        tools.append("exit_level")          # 直播时观众/用户可以要求退出关卡
    from .action_policy import permissions_for
    if (not is_explore(cfg) and getattr(cfg, 'play_scope', 'chapter') not in ('visited', 'map_task')
            and permissions_for(cfg).restart_chapter):
        tools.append('goto_room')
    if getattr(cfg, 'free_target', False):
        tools.append('switch_target')       # 速通整章、通关后继续：自己切换目标章节与面
    if getattr(cfg, 'console_unlock', False):
        tools.append('console_command')     # 只放行解锁与心数的游戏控制台命令
    if has_cutscene_tool(cfg):
        tools.append("cutscene")
    from .sim_mode import controller_sim
    if getattr(cfg, "sim_assist", False) or controller_sim(cfg):   # Claude 开模拟器时直接用 /sim，不经 simulate
        tools.append("simulate")            # 探索模式的限额短路线预测
    from .detour import enabled as detour_enabled
    if detour_enabled(cfg):
        tools.append("travel")              # 计划外地图：请主控代为换图（travel.py）
    return tools


def describe(cfg) -> str:
    """日志与 HUD 用的模式说明，例如"速通模式（开模拟器）+ 直播"。"""
    mode = mode_of(cfg)
    if mode == SPEEDRUN:
        text = MODE_NAMES[mode] + ("（开模拟器）" if getattr(cfg, "sim", False) else "（关模拟器）")
    else:
        text = MODE_NAMES[mode] + ("（限额短路线预测）" if getattr(cfg, "sim_assist", False) else "")
    text += " + 直播" if getattr(cfg, "live", False) else ""
    return (text + (" · 仅录制解说" if getattr(cfg, "formal_thought", False) else "")
            + (" · 节省上下文" if getattr(cfg, "save_context", False) else ""))
