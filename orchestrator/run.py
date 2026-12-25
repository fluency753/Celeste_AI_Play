"""主控入口：进入存档 → 接管游戏 → 启动游戏工具服务 → 启动智能体 → 收尾。

用法（在仓库根目录）：
    python -m orchestrator.run --agent dev-opus --save test --model opus --no-record
    python -m orchestrator.run --agent dev-opus --save test --model opus --max-minutes 20 --effort medium --no-record
    python -m orchestrator.run --agent dev --save test --no-agent --no-record   # 只启动工具服务，用于手动调试
    python -m orchestrator.run --agent opus5.5 --save opus5.5 --model opus --chapters 0,1,2   # 正式挑战（速通模式；Claude 执行器本机构建了模拟器时默认开放 /sim，Codex 的模拟能力默认关闭；默认游戏内 HUD 与 OBS 录屏）
    python -m orchestrator.run --agent opus5.5 --save opus5.5 --resume runs/opus5.5/<时间戳>     # 中断后续跑（沿用原来的开关）

也可以在控制台（python -m overlay.console）里设置并启动。

OBS 录屏默认开启：OBS 没在运行时主控自己启动它（专用配置文件与场景集合，最小化到托盘），结束时关掉它；
OBS 已经开着就直接用、结束时不关。--no-record 关闭录屏，不启动也不调用 OBS。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import importlib.util
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .prompting import current_rules_note, next_chapter_prompt, resume_prompt
from .runtimes import RUNTIMES, runtime
from .config import CHAPTER_SIDS, REPO_ROOT, RunConfig, chapter_name, chapter_name_by_id
from .container import ensure_container
from .game_session import GameSession, summit_epilogue_source
from .kb_study import KbStudy
from .execution import ENVIRONMENTS, execution_environment, workspace_capabilities
from .recording_lifecycle import pending_recording
from .metrics import Metrics
from .http_service import http_service
from .tool_gate import add_gate_route
from .recording import Recorder, RecordingError, RecordingHalt, options_from
from .live import LiveStatus
from .modes import EXPLORE, KNOWLEDGE_OF_MODE, MODE_OF_KNOWLEDGE, SPEEDRUN, describe as describe_mode
from .playback import Playback
from .server import TRANSPORT_SECURITY, build_server
from .session_store import load_json, write_json
from . import run_log


class PlayerOwnershipError(RuntimeError):
    """A managed Player never obtained a usable, exclusively owned thread."""


class GameStartRejected(RuntimeError):
    """Game startup checks reported a refusal to the user."""


def parse_args() -> tuple[RunConfig, argparse.Namespace]:
    # The lease is acquired from the full flag names before parsing can contact the game.
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 allow_abbrev=False)
    ap.add_argument("--agent", required=True, help="智能体标签，用于日志目录与独立配置目录，如 opus5.5、dev-opus")
    ap.add_argument("--engine", choices=list(RUNTIMES), default=None,
                    help="独立执行器：claude（原有）、codex（原生 GPT，复用 Codex 登录）")
    ap.add_argument("--prepared", help="复用 preparation 完成的知识库准备与独立会话（校验知识库未变化）")
    ap.add_argument("--codex-player-login", action="store_true", help="新工作区使用项目持久的 Codex player 登录")
    ap.add_argument('--take-over-player', action='store_true',
                    help='续跑桌面 Player 时，由主控独占接管原 Codex 线程并改用 HUD 交互')
    ap.add_argument("--start-paused", action="store_true", help="原生 GPT 启动后保持暂停，可先聊天再点继续")
    callback_args = ap.add_mutually_exclusive_group()
    callback_args.add_argument('--pause-callback-command', default=None,
                    help='阻塞／错误暂停时在宿主执行的通知命令；默认关闭，命令行续跑沿用原命令（控制台续跑用当前本机设置），显式空字符串关闭')
    callback_args.add_argument('--no-pause-callback', dest='pause_callback_command', action='store_const', const='',
                              help='关闭本次运行的阻塞／错误回调（包括续跑）')
    finish_args = ap.add_mutually_exclusive_group()
    finish_args.add_argument('--finish-callback-command', default=None, help='试玩终止并收尾后在宿主执行的通知命令')
    finish_args.add_argument('--no-finish-callback', dest='finish_callback_command', action='store_const', const='',
                             help='关闭本次运行的试玩结束回调（包括续跑）')
    goal_args = ap.add_mutually_exclusive_group()
    goal_args.add_argument("--goal", metavar="TEXT", help="启动时登记本次试玩的文字目标")
    goal_args.add_argument("--goal-file", type=Path, metavar="JSON", help="从 UTF-8 JSON 登记试玩目标和自动停止条件")
    goal_args.add_argument("--map-task", help="按已加载地图设置范围与顺序目标（JSON）；续跑只允许在原目标之后追加")
    ap.add_argument("--mode", choices=["speedrun", "explore"], default=None,
                    help="游玩模式（二选一）：speedrun 速通模式（Claude 执行器默认）：完整知识库，可选是否开放预置模拟器；"
                         "explore 探索模式（原生 GPT 默认）：只有基本操作与工具说明，不开放模拟器文件，可选限额短路线预测。"
                         "直播模式用 --live 叠加")
    ap.add_argument("--knowledge", choices=["explore", "full"], default=None,
                    help="旧参数，等同 --mode：full = speedrun，explore = explore")
    ap.add_argument("--save", required=True, help="游戏内存档名，如 test、opus5.5、fable5.1")
    ap.add_argument("--save-slot", type=int, help="已有存档的槽位编号；同名存档通过槽位区分")
    ap.add_argument('--cutscene-mode',choices=['auto','agent'],default=None,help='导航与剧情：auto 主控托管选关、剧情与结算；agent 智能体自理')
    ap.add_argument('--allow-chapter-reset', action=argparse.BooleanOptionalAction, default=None,
                    help='允许菜单重启章节和未通关返回地图/保存退出，默认禁止')
    for action, label in (('restart-chapter','重启章节'), ('return-to-map','返回地图'), ('save-quit','保存并退出')):
        ap.add_argument('--allow-' + action, action=argparse.BooleanOptionalAction, default=None, help=label + '权限，默认禁止')
    ap.add_argument('--allow-detour', action=argparse.BooleanOptionalAction, default=None,
                    help='允许去计划外的已解锁地图：单章或顺序范围下，智能体可自行用暂停菜单返回地图，去别的已解锁官方章节、面与'
                         '检查点（例如收集水晶之心）再回来，计划不变，计划章节通关才结束；开启时一并允许返回地图。默认禁止，续跑沿用')
    ap.add_argument('--scope',choices=['chapter','campaign','visited'],default=None,help='单章、顺序游玩或在已到访地图内自由进出；独立于停止目标')
    ap.add_argument('--completion-policy',choices=['stop','continue'],default=None,help='计划通关后停止或继续探索；已到访地图默认继续，其他范围默认停止')
    ap.add_argument("--create-save", action="store_true", help="显式新建独立存档：放在现有最新存档的下一个槽位（不填中间的空位），只允许从序章开始；名称允许重复")
    ap.add_argument("--model", default="opus", help="Claude Code 模型别名：opus / fable 等（默认 opus）；第三方提供方写它的模型名")
    ap.add_argument("--provider", default="anthropic",
                    help="模型提供方（configs/providers.json）：anthropic（默认，Claude 订阅）、deepseek 等。"
                         "第三方提供方的 API 密钥只从本机读取（configs/local.providers.json 的 key_file，或环境变量）")
    ap.add_argument("--effort", default="high", help="推理强度标识，支持的档位由所选模型决定")
    ap.add_argument("--max-minutes", type=float, default=1000.0, help="现实时间上限（分钟，默认 1000）；目标以游戏内计时为主，这里只防止无限运行")
    from .speedrun_goal import parse_target_seconds
    timed_goal = ap.add_mutually_exclusive_group()
    timed_goal.add_argument('--speedrun-target-seconds', dest='speedrun_target_ticks', type=parse_target_seconds,
                            help='单章整章速通：有效通关的原生章节计时须严格低于此秒数')
    timed_goal.add_argument('--no-speedrun-target', action='store_true', help='续跑时清除整章速通时间目标')
    ap.add_argument("--bridge-port", type=int, default=47774)
    ap.add_argument('--recording-mode', choices=('chapter','continuous'), default=None, help='新运行默认按章独立录像；continuous跨章连续录制')
    for menu in ('chapter-select','file-select','main-menu'):
        ap.add_argument('--freeze-'+menu, action=argparse.BooleanOptionalAction, default=None, help='接管时冻结此菜单的就绪界面')
    ap.add_argument("--mcp-port", type=int, default=47780)
    ap.add_argument('--celeste-dir', default=None,
                    help='这次运行接管的游戏目录（两条控制线同时跑时，第二条线指向它的 AI 副本，见 docs/两条控制线.md）；'
                         '不给时照旧按 CELESTE_DIR 与控制台的游戏位置找；续跑沿用原运行记下的目录')
    ap.add_argument("--play-speed", type=int, help="动作推进速度（每次渲染推进几帧，限时速通练习默认 4，其余默认 1）")
    ap.add_argument("--auto-speed", type=int, default=1, help="转场、剧情、重生段的推进速度；1 与原版一致，大于 1 为快进（只用于调试，录像会失真）")
    ap.add_argument("--chapter", type=int, help="进入的章节编号：0 序章、1 被遗弃之城、2 旧址；默认进入选章页当前选中的章节")
    ap.add_argument('--summit-epilogue', action=argparse.BooleanOptionalAction, default=True,
                    help='整章 7A 默认附带尾声；用 --no-summit-epilogue 关闭自动加入')
    ap.add_argument("--chapters", help="依次通关的章节编号，逗号分隔，例如 0,1,2（正式挑战）：一章通关后主控自动走完结算画面、"
                                       "进入下一章，智能体接着玩；给了它就不用 --chapter")
    ap.add_argument("--segments", help="按段通关：逗号分隔，每项是 章节（整章）、章节.段 或 章节.起-止，例如 1.1-2,2,9.3。"
                                       "段 k 从检查点 k（0 = 章节开头）到下一个检查点或通关；同一章里相邻的段连续游玩，"
                                       "不相邻时主控直接传送到下一段的起点（需要桥接 1.0.6）。不能与 --chapter / --chapters 合用")
    ap.add_argument("--skip-enter", action="store_true", help="已在关卡内且可操作时，跳过菜单宏")
    player = ap.add_mutually_exclusive_group()
    player.add_argument("--no-agent", action="store_true", help="不启动智能体，只运行工具服务直到 Ctrl+C")
    player.add_argument('--external-player', metavar='THREAD_ID',
                        help='让已有的本机 Codex 桌面会话经 MCP 执行正式限时速通，由主控计预算、录制并核验成绩')
    ap.add_argument('--external-player-wake', action=argparse.BooleanOptionalAction, default=None,
                    help='Windows 桌面速通：按继续时唤起原会话，确认模型开跑后才计时')
    ap.add_argument('--native-continuation', action=argparse.BooleanOptionalAction, default=None,
                    help='试验：由受管 Codex Goal 或 Claude Code 托管钩子续轮')
    ap.add_argument("--autocompact", help="上下文自动压缩的窗口大小：auto，或 100000~1000000 的 token 数。不写时依次取模型档案（providers.json 模型行）、提供方的设置，开了节省上下文时用 500000，否则用 Claude Code 默认；续跑沿用原运行显式设的值")
    ap.add_argument("--no-study", action="store_true", help="跳过开始前的读知识库阶段（调试用）")
    ap.add_argument("--study-minutes", type=float, default=60.0,
                    help="准备阶段（读知识库、写笔记）的上限分钟数，不计入现实用时；到时自动开放游戏工具")
    ap.add_argument("--max-usage", type=float, default=None,
                    help="可选：订阅额度 5 小时或 7 天窗口的已用比例达到该值（0~1）就提前暂停智能体、等额度重置后接着玩；"
                         "不写时按提供方的用量设置，默认不设，一直用到额度真正用完（用完时同样冻结游戏、等重置后接着玩）")
    ap.add_argument("--ref-workspace", action="append", default=None, metavar="标签",
                    help="把另一个智能体的工作区（workspaces/<标签>）只读挂到容器的 /ref/<标签>，可写多次；需要容器运行方式。"
                         "续跑不写时沿用原运行的设置")
    ap.add_argument("--host-memory-limit-gb", type=float, default=None,
                    help="可选：本机物理内存总用量上限（GB，含本机其他进程）。设了就约每 5 秒把本机实际内存写到工作区 game/host_memory.json，"
                         "超过时随下一次工具结果提醒智能体一次（回落后再超过会再提醒），不暂停试玩；续跑沿用原运行的值")
    ap.add_argument('--free-target', action=argparse.BooleanOptionalAction, default=None,
                    help='速通整章、通关后继续时，智能体可用 switch_target 自己切换目标章节与面（入场门禁、goto_room、练习存读档'
                         '与有效通关随之改变）。默认关，续跑沿用')
    ap.add_argument('--console-unlock', action=argparse.BooleanOptionalAction, default=None,
                    help='智能体可用 console_command 执行游戏控制台命令，只放行解锁关卡（cheat）与心数（hearts）；'
                         '在从章首开始、计时有效的关卡里不能用。默认关，续跑沿用')
    ap.add_argument("--hud-port", type=int, default=47790, help="HUD 页面与数据的端口（OBS 浏览器源与置顶窗口都连它）")
    ap.add_argument("--limit-planning", action="store_true",
                    help="模拟规划硬限额：按章节记录，每进入一个没来过的房间按房间大小存入轮次，死亡补 1 轮，"
                         "每次有效主控批量预测消耗一轮，不限制工作区程序；自动重试关闭。开了它预置模拟器改由主控提供"
                         "（两个执行器相同，不挂 /sim）")
    ap.add_argument("--free-planning", action="store_true", help=argparse.SUPPRESS)  # 旧开关：现在不限制就是默认
    ap.add_argument("--rounds-per-room", type=int, default=3,
                    help="（--limit-planning 时）一屏大小（320×180，1A 第一个房间）的新房间存入的规划轮次（默认 3，至少 3）；大房间按 --room-scale 放大")
    ap.add_argument("--room-scale", type=float, default=2.0,
                    help="房间的长、高每变成这么多倍，存入的轮次乘这么多（默认 2，即与面积成正比），向上取整")
    ap.add_argument("--playback", dest="playback", action="store_true", default=None,
                    help="规划回放（新运行默认关闭；续跑沿用原运行）：把主控预测的路线按轮画进游戏给观众看（"
                         "关模拟器时画智能体用 show.trajectory() 交来的轨迹，需要在提示词里让智能体主动写推演程序并按这个接口交轨迹）；"
                         "回放不推进游戏、不计章节计时")
    ap.add_argument("--no-playback", dest="playback", action="store_false",
                    help="关闭规划回放（新运行的默认）：不把推演过的路线画进游戏")
    ap.add_argument("--no-hud", action="store_true", help="不在主控进程里启动 HUD 服务（也不打开置顶 HUD 窗口）")
    ap.add_argument("--hud-mod", dest="hud_mod", action="store_true", default=None,
                    help="HUD 以 MOD 形式显示在游戏画面右上角（不开直播时默认开启）：旧版卡片加解说历史，章节计时逐帧准确；"
                         "不打开置顶 HUD 窗口，OBS 浏览器源里的网页 HUD 也不显示。需要桥接 0.13.0")
    ap.add_argument("--no-hud-mod", dest="hud_mod", action="store_false",
                    help="不用游戏内 HUD，用网页 HUD（置顶窗口与 OBS 浏览器源；直播模式默认）")
    ap.add_argument("--no-hud-window", action="store_true",
                    help="不在屏幕上打开网页 HUD 窗口（用网页 HUD 时默认打开：独立窗口，可拖动、缩放、切换置顶，关闭后留在托盘；"
                         "录像里的 HUD 不受影响）")
    ap.add_argument("--record", dest="record", action="store_true", default=None,
                    help="OBS 录屏（默认开启，写不写都一样）：OBS 没在运行时主控自己启动它，用锁步插件只录游戏真正推进的帧"
                         "（和规划回放帧），成片（完整版与纯享版）在日志目录的 recording/ 下；结束时关掉主控启动的 OBS")
    ap.add_argument("--no-record", dest="record", action="store_false",
                    help="关闭 OBS 录屏：不启动、不调用 OBS，也不录制")
    ap.add_argument("--keep-obs-open", action="store_true",
                    help="结束时保留主控启动的 OBS（直播时使用）；锁步录像仍正常收尾，OBS 配置选择可在手动关闭后用 tools/obs_setup.py restore 还原")
    music = ap.add_mutually_exclusive_group()
    music.add_argument("--continuous-music", dest="continuous_music", action="store_true", default=None,
                       help="游戏冻结时 BGM 继续播放，音效暂停；录像使用校准后的固定音频偏移")
    music.add_argument("--freeze-music", dest="continuous_music", action="store_false",
                       help="游戏冻结时音乐一起暂停（录像可按静音恢复边自动校准声音）")
    ap.add_argument("--record-marker", action="store_true", help="录制时在画面左下角画帧号条码（只用于校准）")
    ap.add_argument("--ffmpeg", help="ffmpeg 路径（默认：configs/local.recording.json → PATH → winget 安装位置）")
    ap.add_argument("--record-video-args", help="ffmpeg 视频编码参数（默认见 configs/recording.json）")
    ap.add_argument("--audio-offset-ms", type=float, help="声音相对画面的偏移毫秒数（默认用校准结果，见 configs/local.recording.json）")
    ap.add_argument("--sim", dest="sim", action="store_true", default=None,
                    help="开放速通的预置模拟器（需自配 sim/dist）。不限额时本机 sim/dist 只读挂到容器的 /sim、"
                         "智能体直接调用，每次停下把当前帧的完整场景写到 /workspace/game/sim_state.json（容器运行方式下本机构建了模拟器时默认开启）；"
                         "同时开 --limit-planning 时改为主控私有的限额预测，不向 agent 开放模拟器文件；Codex 默认关闭模拟器")
    ap.add_argument("--sim-assist", action=argparse.BooleanOptionalAction, default=None,
                    help="只用于探索模式：有额度的短路线预测（默认关闭；需自配标准模拟器 sim/dist；续跑沿用原运行）；不向智能体开放模拟器文件")
    ap.add_argument('--sim-relay', action=argparse.BooleanOptionalAction, default=None,
                    help='不限额速通：通过断网管道调用主控模拟器，原 /sim 接口可继续使用')
    ap.add_argument("--stiffness", action=argparse.BooleanOptionalAction, default=None,
                    help="只用于探索模式：思考僵直（默认关；续跑沿用原运行）。一次冻结里思考、运行工具的时间各自满 2.5 分钟后，"
                         "按比例在下一次 act 前让角色保持上一帧的按键僵直（思考每 2.5 分钟 0.2 秒、工具每 2.5 分钟另加 0.4 秒，"
                         "见可调参数 stiff_unit_s、stiff_think_s、stiff_tool_s），不计入 act 的帧数上限")
    ap.add_argument('--token-drift', action=argparse.BooleanOptionalAction, default=None,
                    help='探索模式：按新增输出 token 保持最后输入推进游戏；默认关闭，比例用 --tune tokens_per_frame=500 设置，与思考僵直互斥')
    ap.add_argument("--collision-image", choices=("always", "room", "off"), default=None,
                    help="工具结果里附碰撞图：always 每次，room 只在进新房间与 observe 时，off 不附（工作区里每次照样写图）；"
                         "不写时续跑沿用原配置；未配置时统一默认 room")
    ap.add_argument("--formal-thought", action=argparse.BooleanOptionalAction, default=None,
                    help="仅录制解说（默认关；续跑沿用原运行）：冻结期间 narrate 写的控制台解说显示在控制台（Claude Code 执行器"
                         "汉字不超过 120 个，可调参数 thought_temp_max_hanzi）；act 的 thought 是录制解说，写一句给观众的"
                         "对外播报即可，不需要复述推理过程（汉字不超过 30 个），游戏内 HUD 只显示当前这一句，字号更大")
    ap.add_argument("--save-context", action=argparse.BooleanOptionalAction, default=None,
                    help="节省上下文（新运行默认开；续跑沿用原运行，没记过的旧运行按关，免得章节中途换返回格式）："
                         "act 结果更简短（轨迹不写列名、实体只列起止位置不同的、没僵直不写僵直说明；同一房间里观测文件只给一行、"
                         "不列可选推理强度、不重复本房间范围、Madeline 只写非默认项）；提示词的程序一节建议精简输出；"
                         "Claude 执行器没另设 --autocompact（模型档案与提供方也没设）时自动压缩窗口用 500000")
    ap.add_argument("--live", dest="live", action="store_true", default=None,
                    help="直播模式（默认关，可与速通或探索模式叠加）：HUD 默认用可交互的网页形式，解说计时 10 秒，"
                         "可按用户要求退出关卡；速通 + 直播不改变速通目标，探索 + 直播另加直播节奏")
    ap.add_argument("--no-live", dest="live", action="store_false",
                    help="不开直播模式（默认）；续跑时用来关掉原运行的直播模式")
    ap.add_argument("--no-sim", dest="sim", action="store_false",
                    help="速通模式里关模拟器的版本：不开放预置模拟器，智能体只能用自己的办法通关；提示词不教打法，只写目标、规则与工具接口"
                         "（算出的逐帧轨迹可以用工作区的 show.trajectory() 交给系统画出来）")
    ap.add_argument("--runtime", choices=["container", "host"], default="container",
                    help="container：智能体在 Docker 容器里运行（默认）；host：在本机运行且只开放游戏工具（M2 的过渡方式）")
    ap.add_argument("--environment", choices=tuple(ENVIRONMENTS),
                    help="智能体执行环境。container 使用隔离容器，host 使用本机权限；默认沿用已有会话或运行预置。")
    ap.add_argument("--host-retry-token-file", type=Path,
                    help="已有本机桌面会话调用计划重算所用的本机令牌文件；其余游戏工具沿用现有连接。")
    ap.add_argument("--quota-wait", action=argparse.BooleanOptionalAction, default=None,
                    help="Claude 额度用完时是否等待：等待时游戏保持冻结，额度重置后接着同一个会话继续；--no-quota-wait 直接停止。Codex 账户额度耗尽时保留现场并停止，额度恢复后续跑。"
                         "不写时按提供方的用量设置（configs/local.providers.json 的 usage），默认等待")
    ap.add_argument("--quota-wait-max-hours", type=float, default=None,
                    help="额度重置还要等超过这么多小时就停止本次运行（之后可用 --resume 续跑）；不写时按提供方的用量设置，默认 24")
    ap.add_argument("--quota-wait-cap-seconds", type=float, help=argparse.SUPPRESS)  # 只用于测试：等待额度的最长秒数
    ap.add_argument("--no-net-wait", action="store_true",
                    help="关闭模型服务不可用时的自动等待（含 Codex 容量不足；默认保留接管和录制、暂停计时并重试原会话；"
                         "Codex 关闭等待后仍保留接管供手动续跑）")
    ap.add_argument("--net-wait-max-hours", type=float, default=24.0,
                    help="模型服务连续这么多小时不可用就停止本次运行并保留接管（之后可用 --resume 续跑），默认 24")
    ap.add_argument("--net-wait-cap-seconds", type=float, help=argparse.SUPPRESS)  # 只用于测试：每次网络等待的最长秒数
    ap.add_argument("--tune", action="append", metavar="名称=值", default=[],
                    help="修改一个可调参数（可以写多个），例如 --tune playback_speed=4 --tune explore_program_s=20；"
                         "全部参数与默认值见 docs/USAGE.md 的\"可调参数\"一节（orchestrator/tuning.py）。续跑沿用原运行改过的参数")
    ap.add_argument("--kb-deny", metavar="文件,...",
                    help="不给智能体看的知识库文件（知识库内的相对路径，逗号分隔，例如 techniques.md,reference/celeste_wiki/Tech.md）："
                         "这些文件不挂进容器，也不在准备阶段要求阅读。默认全部可读。续跑沿用")
    ap.add_argument("--kb-allow", metavar="文件,...",
                    help="探索模式额外开放的速通知识库文件（写成 speedrun/<kb 内的相对路径>，逗号分隔，例如 "
                         "speedrun/techniques.md）：挂在 /kb/speedrun/ 下，选读、不要求准备阶段读完。默认不开放。续跑沿用")
    ap.add_argument('--kb-required', metavar='JSON',
                    help='逐项覆盖必读状态的 JSON 对象，键是知识库路径，值是 true 或 false。续跑沿用')
    ap.add_argument("--kb-extra", metavar="目录",
                    help="追加本机资料：把这个目录（相对路径按仓库根目录算，例如 local/kb_extra/<系列>）里的文件加进挂给"
                         "智能体的 /kb，同名文件覆盖默认版本。用于某个系列赛自己加的资料，不入库、不影响别的运行。"
                         "续跑沿用；传空字符串取消")
    ap.add_argument("--profile", metavar="编号",
                    help="用哪份配置（控制台顶部的\"配置\"，local/profiles/<编号>/）：提示词修改、个人追加要求与知识库修改从这份配置读取；"
                         "default = 仓库默认。不写时用本机原有设置（local/prompts/、local/personal_prompts.json、local/kb_edits/），"
                         "与没有配置功能时相同。续跑沿用原运行的配置")
    ap.add_argument("--resume", metavar="RUN_DIR",
                    help="续跑一次中断的运行（主控退出、断电以外的意外）：游戏须仍冻结在原处；接着原来的章节队列、"
                         "统计与 Claude Code 会话。模型、推理强度、章节、--sim 等沿用原运行的设置")
    ap.add_argument("--fresh-session", action="store_true",
                    help="与 --resume 一起用：不接原来的 Claude Code 会话，开一个新会话（原会话无法恢复时用）")
    ap.add_argument('--use-machine-settings', action='store_true',
                    help='续跑采用当前本机 HUD、ffmpeg、OBS 保留偏好与暂停回调命令；连接、原执行环境、容器资源及在用录像沿原约束。控制台续跑自动启用')
    ap.add_argument("--new-recording", action="store_true",
                    help="与 --resume 一起用：原录像接不上时（OBS 关了或崩溃、独立音频停了）放弃它，这次续跑另起一段录像")
    ap.add_argument("--note-file", metavar="FILE",
                    help="与 --resume 一起用：把这个文件（UTF-8 文本）的内容作为用户留言，附在续跑发给智能体的第一条消息里"
                         "（在主控的续跑说明之后；Claude另附当前配置及指南，无文件工具时附完整规则），例如章节之间的说明与新增资料的阅读要求")
    args = ap.parse_args()
    args.initial_goal = None
    if args.goal is not None or args.goal_file is not None:
        if args.no_agent:
            ap.error("--goal 和 --goal-file 需要启动试玩 agent")
        from .goals import validate_goal
        try:
            goal = (json.loads(args.goal_file.read_text(encoding="utf-8-sig"))
                    if args.goal_file is not None else {"text": args.goal})
            args.initial_goal = validate_goal(goal)
        except (OSError, ValueError) as exc:
            ap.error(f"启动目标无效：{exc}")
    explicit_budget = any(arg == '--max-minutes' or arg.startswith('--max-minutes=') for arg in sys.argv[1:])
    previous = args.previous = load_previous(args.resume, inherit_wall_budget=not explicit_budget) if args.resume else None
    saved_player = previous['state'].get('external_player') if previous else None
    if args.take_over_player:
        if not saved_player or args.external_player or args.prepared or args.no_agent:
            ap.error('--take-over-player 需要续跑一个原桌面 Player，且不能同时绑定桌面、复用准备会话或启动调试服务')
        if args.engine not in (None, 'codex') or args.environment not in (None, 'host'):
            ap.error('--take-over-player 只支持宿主机 Codex')
        try:
            takeover_thread = str(uuid.UUID(saved_player))
        except (ValueError, TypeError, AttributeError):
            ap.error('原运行的 Codex 桌面线程 ID 无效')
        # Preserve the source run. The normal managed resume path acquires the native writer.
        previous = args.previous = {**previous, 'state': {**previous['state'],
            'external_player': None, 'external_player_wake': False, 'host_retry_token_file': None, 'session_id': takeover_thread,
            'session_pending': False, 'environment': 'host', 'runtime': 'host'}}
        saved_player = None
        args.engine, args.environment = 'codex', 'host'
    if previous and args.external_player and args.external_player != saved_player:
        ap.error('续跑须使用原桌面会话，不能变更 Player 或将已有运行改为桌面接管')
    if external_player := args.external_player or saved_player:
        try:
            external_player = str(uuid.UUID(external_player))
        except (ValueError, TypeError, AttributeError):
            ap.error('--external-player 需要有效的 Codex 桌面会话 ID')
        if args.no_agent or args.prepared or args.fresh_session or args.note_file or args.codex_player_login:
            ap.error('已有桌面会话由本机桌面端管理，不能同时指定调试服务、准备会话、另开会话、续跑留言或独立登录')
        if args.engine not in (None, 'codex'):
            ap.error('--external-player 使用 Codex 桌面会话')
        args.engine = 'codex'
    args.note_text = None
    if args.note_file:
        if not args.resume:
            raise SystemExit("--note-file 只能和 --resume 一起用")
        try:
            args.note_text = Path(args.note_file).read_text(encoding="utf-8-sig").strip()
        except OSError as exc:
            raise SystemExit(f"读不了 --note-file：{exc}") from exc
        if not args.note_text:
            raise SystemExit("--note-file 是空的")
    if previous:
        state = previous["state"]
        inherited = ("model", "effort", "max_minutes", "runtime", "provider", "celeste_dir")
        from .lines import controller_ports
        args.bridge_port, args.mcp_port = controller_ports(sys.argv[1:], state=state)
        for key in inherited:
            flag = f"--{key.replace('_', '-')}"
            if not any(a == flag or a.startswith(flag + "=") for a in sys.argv):
                setattr(args, key, state.get(key, getattr(args, key)))
        if not any(a == "--effort" or a.startswith("--effort=") for a in sys.argv):
            # 推理强度沿用中断时生效的那个（智能体可能用 set_effort 调整过），而不是开局的值
            args.effort = previous["metrics"].get("effort") or args.effort
        if args.sim is None:
            args.sim = bool(state["sim"])
        if not args.limit_planning and not args.free_planning:
            args.limit_planning = bool(state.get('pause_limit', False))
        for key in ('rounds_per_room', 'room_scale'):
            flag = '--' + key.replace('_', '-')
            if not any(a == flag or a.startswith(flag + '=') for a in sys.argv):
                setattr(args, key, state.get('planning_rules', {}).get(key, getattr(args, key)))
        if args.live is None:
            # 直播模式记在 live_mode 里；之前的运行（live 表示实时展示）不算直播
            args.live = bool(state.get("live_mode", False))
        if args.record is None:
            args.record = bool(state.get("record", True))
        if args.hud_mod is None and "hud_mod" in state:
            args.hud_mod = bool(state["hud_mod"])
        if args.playback is None:
            args.playback = bool(state.get("playback", True))
        args.skip_enter = True
        args.no_study = True
    machine_origin = None
    if args.use_machine_settings:
        if not previous:
            ap.error('--use-machine-settings 只能与 --resume 一起使用')
        from .machine_settings import apply_resume_machine
        try:
            machine_origin = apply_resume_machine(args, previous['state'], sys.argv[1:])
        except ValueError as exc:
            ap.error(str(exc))
        print('[run] 续跑采用当前本机 HUD、ffmpeg、OBS 保留偏好与回调命令；连接、执行环境、容器资源及录像沿原约束', flush=True)
    cfg = RunConfig(agent=args.agent, save=args.save, model=args.model, effort=args.effort, provider=args.provider,
                    bridge_port=args.bridge_port, mcp_port=args.mcp_port, max_minutes=args.max_minutes,
                    play_speed=args.play_speed if args.play_speed is not None else 1,
                    auto_speed=args.auto_speed, skip_enter=args.skip_enter)
    from .pause_callback import COMMAND_KEYS, validate_command
    try:
        for key, label in zip(COMMAND_KEYS, ('暂停', '试玩结束')):
            value = getattr(args, key)
            if value is None:
                value = previous['state'].get(key, '') if previous else ''
            setattr(cfg, key, validate_command(value, label))
    except ValueError as exc:
        ap.error(str(exc))
    cfg.chapter = args.chapter
    cfg.recording_mode = args.recording_mode or ((previous['state'].get('recording_mode') or 'continuous') if previous else 'chapter')
    for key, default in (('freeze_chapter_select',True),('freeze_file_select',False),('freeze_main_menu',False)):
        value=getattr(args,key)
        setattr(cfg,key, value if value is not None else previous['state'].get(key,False) if previous else default)
    from .action_policy import ActionPermissions, configure, permissions_from_state
    saved_scope = previous['state'].get('play_scope', 'chapter') if previous else 'chapter'
    cfg.play_scope = args.scope or saved_scope
    saved_task = previous['state'].get('map_task') if previous else None
    if args.map_task is not None or saved_task is not None or saved_scope == 'map_task':
        from .map_task import read_checkpoint, resume_spec, validate_task
        try:
            requested = validate_task(json.loads(args.map_task)) if args.map_task is not None else None
            if previous:
                cfg.map_task = resume_spec(read_checkpoint(previous['dir'], saved_task), requested)
            else:
                cfg.map_task = requested
        except (OSError, ValueError) as exc:
            ap.error(str(exc))
        if (args.scope or args.chapter is not None or args.chapters or args.segments or args.create_save
                or args.allow_detour or args.cutscene_mode == 'auto' or args.goal or args.goal_file
                or args.speedrun_target_ticks is not None):
            ap.error('地图任务使用独立范围与条件，导航与剧情由智能体自理')
        cfg.play_scope = 'map_task'
    choosing_visited = cfg.play_scope == 'visited' and saved_scope != 'visited'
    from .play_scope import completion_policy
    saved_policy = previous['state'].get('completion_policy') if previous and not choosing_visited else None
    try:
        cfg.completion_policy = completion_policy(
            cfg.play_scope, args.completion_policy if args.completion_policy is not None else saved_policy)
    except ValueError as exc:
        ap.error(str(exc))
    permissions = ActionPermissions()
    previous_control = None
    if previous:
        from .control import RunControl, control_database
        if control_database(previous['dir']).is_file():
            previous_control = RunControl(previous['dir'])
        permissions = permissions_from_state(previous['state'], previous_control.action_permissions_preference()
                                             if previous_control else None)
    if choosing_visited or (cfg.map_task and not previous):
        permissions = permissions.update({'restart_chapter':True, 'return_to_map':True})
    if args.allow_chapter_reset is not None:
        permissions = ActionPermissions.legacy(args.allow_chapter_reset)
    overrides = {key: getattr(args, 'allow_' + key) for key in ('restart_chapter', 'return_to_map', 'save_quit')
                 if getattr(args, 'allow_' + key) is not None}
    if overrides:
        permissions = permissions.update(overrides)
    # 计划外地图：续跑沿用运行中最后一次设置（控制台改过时以它为准），再按这次的命令行覆盖
    previous_detour = None
    if previous:
        previous_detour = previous_control.detour_preference() if previous_control else None
        if previous_detour is None:
            previous_detour = bool(previous['state'].get('allow_detour', False))
    if cfg.play_scope in ('visited', 'map_task'):
        if args.allow_detour:
            raise SystemExit('已到访地图自由探索不使用计划，不需要 --allow-detour')
        cfg.allow_detour = False
    else:
        cfg.allow_detour = bool(args.allow_detour if args.allow_detour is not None else previous_detour)
    if cfg.allow_detour:
        # 开着计划外地图就必须允许暂停菜单的"返回地图"（其他两项不变），否则智能体离不开计划章节
        if args.allow_return_to_map is False or args.allow_chapter_reset is False:
            raise SystemExit('计划外地图开着时需要返回地图权限：不能与 --no-allow-return-to-map（或 --no-allow-chapter-reset）合用，'
                             '要禁止返回地图请同时加 --no-allow-detour')
        if not permissions.return_to_map:
            permissions = permissions.update({'return_to_map': True})
    configure(cfg, permissions)
    cfg.create_save = args.create_save
    cfg.cutscene_mode = args.cutscene_mode or (previous['state'].get('cutscene_mode','auto') if previous else 'auto')
    if previous_control and args.cutscene_mode is None:
        cfg.cutscene_mode = previous_control.cutscene_preference() or cfg.cutscene_mode
    if cfg.play_scope in ('visited', 'map_task') or cfg.completion_policy == 'continue':
        if args.cutscene_mode == 'auto':
            raise SystemExit('自由探索或通关后继续须使用 智能体自理模式，由智能体操作结算与选章')
        cfg.cutscene_mode = 'agent'
    if cfg.play_scope == 'visited':
        if args.create_save:
            raise SystemExit('已到访地图自由探索需要已有存档；新存档请先正常游玩')
        if args.chapters or args.segments:
            raise SystemExit('已到访地图自由探索不使用 --chapters 或 --segments 顺序计划')
    cfg.save_slot = args.save_slot if args.save_slot is not None else previous['state'].get('save_slot') if previous else None
    if cfg.map_task and (cfg.save_slot is None or previous and cfg.save_slot != previous['state'].get('save_slot')):
        ap.error('地图任务须指定已有存档槽位，续跑沿用原槽位')
    if cfg.play_scope == 'visited' and cfg.save_slot is None:
        raise SystemExit('已到访地图自由探索须显式指定 --save-slot')
    if cfg.save_slot is not None and (cfg.save_slot < 0 or args.create_save):
        raise SystemExit('--save-slot 须为非负槽位编号，不能与 --create-save 合用')
    from .segments import fetch_table, load_table
    cfg.checkpoints = load_table()
    if args.segments:
        if args.chapters or args.chapter is not None:
            raise SystemExit("--segments 不能与 --chapter 或 --chapters 合用")
        from .segments import chapters_of, parse_segments, pieces_of
        cfg.checkpoints = cfg.checkpoints or fetch_table(args.bridge_port)
        if not cfg.checkpoints:
            raise SystemExit("找不到检查点表：configs/checkpoints.json 不存在，游戏里的桥接也没有提供（需要 1.0.6）")
        try:
            cfg.plan = pieces_of(parse_segments(args.segments, cfg.checkpoints), cfg.checkpoints)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        cfg.chapters, cfg.chapter = chapters_of(cfg.plan), cfg.plan[0].chapter
    elif args.chapters:
        from .segments import parse_chapters, plan_has_sides
        try:
            pieces = parse_chapters(args.chapters)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        if not pieces:
            raise SystemExit("--chapters 至少要给一个章节编号")
        cfg.chapters = [p.chapter for p in pieces]
        cfg.chapter = cfg.chapters[0]
        if plan_has_sides(pieces):
            # 有 B／C 面：计划按段（Piece 带面）保存；只写 A 面时与原来相同，不设 cfg.plan
            if cfg.play_scope == 'campaign':
                raise SystemExit('顺序游玩（--scope campaign）只按 A 面的官方顺序；要玩 B／C 面请用单章范围列出各章，'
                                 '例如 --chapters 4B,8C')
            if len({(p.chapter, p.side) for p in pieces}) != len(pieces):
                raise SystemExit('--chapters 里同一章的同一面写了两次')
            cfg.plan = pieces
    elif cfg.play_scope=='campaign' and not previous:
        from .play_scope import chapter_sequence
        cfg.chapters=chapter_sequence(cfg.chapter if cfg.chapter is not None else 0,'campaign')
        if not args.summit_epilogue and 7 in cfg.chapters:
            cfg.chapters.remove(8)
        cfg.chapter=cfg.chapters[0]
    if not previous or args.chapters or args.segments:
        from .segments import apply_summit_epilogue
        apply_summit_epilogue(cfg, args.summit_epilogue)
    if args.create_save and (args.resume or args.skip_enter or cfg.chapter != 0):
        raise SystemExit('--create-save 只可从序章新开一局，不能与续跑或跳过进档合用')
    cfg.runtime = args.runtime
    cfg.engine = args.engine or (previous["state"].get("engine", "claude") if previous else "claude")
    cfg.external_player = external_player
    saved_environment = previous['state'].get('environment') if previous else None
    if previous and args.environment and args.environment != saved_environment and not args.fresh_session:
        ap.error('续跑沿用原会话的执行环境；用 --fresh-session 可保留游戏交接并在新环境开会话')
    cfg.environment = args.environment or saved_environment
    if cfg.external_player and cfg.environment and cfg.environment != 'host':
        ap.error('桌面会话只能绑定到本机执行环境')
    token_file = args.host_retry_token_file or ((previous or {}).get('state') or {}).get('host_retry_token_file')
    if token_file:
        if not cfg.external_player:
            ap.error('--host-retry-token-file 只接受已有本机桌面会话')
        cfg.host_retry_token_file = Path(token_file).resolve()
        try:
            token = cfg.host_retry_token_file.read_text(encoding='utf-8').strip()
        except OSError as exc:
            ap.error(f'无法读取桌面重算令牌文件：{exc}')
        if not 32 <= len(token) <= 160 or not token.isascii() or not all(ch.isalnum() or ch in '-_' for ch in token):
            ap.error('桌面重算令牌须为 32–160 个 URL 安全字符')
        cfg._host_retry_token = token
    cfg.external_player_wake = (bool(previous and previous['state'].get('external_player_wake'))
                                if args.external_player_wake is None else args.external_player_wake)
    if cfg.external_player_wake and (not cfg.external_player or os.name != 'nt'):
        ap.error('--external-player-wake 需要 Windows 上已有的 --external-player 会话')
    if cfg.external_player:
        if not math.isfinite(cfg.max_minutes) or cfg.max_minutes <= 0:
            ap.error('桌面速通需要大于零且有限的现实时间预算')
        if previous and cfg.budget_seconds <= float(previous['metrics'].get('elapsed_s') or 0):
            ap.error('这次运行的现实时间预算已用完；请用 --max-minutes 指定大于已用时间的总上限')
    adapter = runtime(cfg.engine)
    if args.mode and args.knowledge and MODE_OF_KNOWLEDGE[args.knowledge] != args.mode:
        raise SystemExit("--mode 与旧参数 --knowledge 不一致，只写 --mode 即可")
    if previous:
        state = previous["state"]
        default_mode = state.get("mode") or MODE_OF_KNOWLEDGE.get(state.get("knowledge_profile", "full"), SPEEDRUN)
    else:
        default_mode = MODE_OF_KNOWLEDGE.get(adapter.default_knowledge, SPEEDRUN)
    cfg.mode = args.mode or (MODE_OF_KNOWLEDGE[args.knowledge] if args.knowledge else default_mode)
    cfg.knowledge_profile = KNOWLEDGE_OF_MODE[cfg.mode]
    if previous and cfg.mode != default_mode:
        raise SystemExit("不能通过 --resume 改变游玩模式（速通 / 探索）；请新开一次运行，避免继承另一种模式的知识")
    cfg.full_control = cfg.mode == SPEEDRUN
    if cfg.full_control:
        # 速通模式开放全部游戏操作：三项权限固定允许（设置类子菜单仍由桥接拦截，见 action_policy.step_options）
        denied = [name for name in ('chapter_reset', 'restart_chapter', 'return_to_map', 'save_quit')
                  if getattr(args, 'allow_' + name) is False]
        if denied:
            raise SystemExit('速通模式固定开放全部游戏操作（重启章节、返回地图、保存并退出），不能用 '
                             + '、'.join('--no-allow-' + name.replace('_', '-') for name in denied) + ' 单独禁止；'
                             '需要限制时请用探索模式')
        configure(cfg, ActionPermissions(True, True, True))
    if not any(a == '--model' or a.startswith('--model=') for a in sys.argv) and not previous:
        cfg.model = adapter.default_model
    if not any(a == '--effort' or a.startswith('--effort=') for a in sys.argv) and not previous:
        cfg.effort = adapter.effort_default()
    adapter.configure(cfg, cfg.provider)
    environment = execution_environment(cfg)
    if cfg.environment:
        cfg.runtime = environment.capabilities.agent_location
    cfg.codex_player_login = cfg.engine == 'codex' and (
        previous['state'].get('codex_player_login') is True if previous else args.codex_player_login)
    if args.prepared and (args.no_study or previous):
        raise SystemExit("--prepared 只用于已准备会话新开一局，不能与 --no-study 或 --resume 合用")
    prepared_metadata = {}
    if args.prepared:
        prepared_metadata = json.loads((Path(args.prepared)/'prepare_summary.json').read_text(encoding='utf-8'))
        if cfg.environment is None and prepared_metadata.get('environment'):
            cfg.environment = prepared_metadata['environment']
            environment = execution_environment(cfg)
            cfg.runtime = environment.capabilities.agent_location
        cfg.codex_player_login = cfg.engine == 'codex' and prepared_metadata.get('codex_player_login') is True
        if not any(a == '--model' or a.startswith('--model=') for a in sys.argv):
            cfg.model = prepared_metadata.get('requested_model') or prepared_metadata['metrics']['model']
        if not any(a == '--effort' or a.startswith('--effort=') for a in sys.argv):
            cfg.effort = prepared_metadata['metrics']['effort']
    # 续跑没另外指定时沿用原运行显式设的窗口（没设过的仍按模型档案、提供方与节省上下文取默认）
    cfg.autocompact = args.autocompact or ((previous["state"].get("autocompact") or None) if previous else None)
    cfg.study = not args.no_study
    cfg.study_minutes = args.study_minutes
    # 用量设置：命令行写了按命令行，否则按提供方账户（configs/local.providers.json 的 usage，见 machine_settings.py）
    from .machine_settings import provider_usage
    usage = provider_usage(cfg.provider_info)
    cfg.max_usage = args.max_usage if args.max_usage is not None else usage["max_usage"]
    cfg.quota_wait = args.quota_wait if args.quota_wait is not None else usage["quota_wait"]
    if args.host_memory_limit_gb is not None and not 1 <= args.host_memory_limit_gb <= 4096:
        ap.error("--host-memory-limit-gb 须在 1～4096 之间")
    cfg.host_memory_limit_gb = (args.host_memory_limit_gb if args.host_memory_limit_gb is not None
                                else (previous["state"].get("host_memory_limit_gb") if previous else None))
    cfg.quota_wait_cap_s = args.quota_wait_cap_seconds
    cfg.quota_wait_max_h = (args.quota_wait_max_hours if args.quota_wait_max_hours is not None
                            else usage["quota_wait_max_hours"])
    cfg.net_wait = not args.no_net_wait
    cfg.net_wait_max_h = args.net_wait_max_hours
    cfg.net_wait_cap_s = args.net_wait_cap_seconds
    capabilities = workspace_capabilities(cfg)
    references = args.ref_workspace if args.ref_workspace is not None else (
        previous["state"].get("ref_workspaces") or [] if previous else [])
    if references and not capabilities.needs_container:
        ap.error("--ref-workspace 需要容器运行方式")
    from .ref_workspace import resolve as resolve_references
    try:
        cfg.ref_workspaces = resolve_references(cfg, references)
    except ValueError as exc:
        ap.error(str(exc))
    if args.sim is None and type(prepared_metadata.get('sim_direct')) is bool:
        args.sim = prepared_metadata['sim_direct']
    if args.sim is None:
        # 新运行：Claude 执行器在容器运行方式、本机构建了预置模拟器（sim/dist，不入库）时默认开放 /sim（与原来相同）；
        # Codex 的预置模拟器须显式开启，不按本机文件存在自动开放。
        from .sim_mode import controller_owned
        args.sim = (not controller_owned(cfg) and capabilities.programs and cfg.mode == SPEEDRUN
                    and (cfg.sim_dir / 'celeste-sim').is_file())
    if cfg.mode == EXPLORE and args.sim:
        raise SystemExit("探索模式不开放模拟器文件（只能用 --sim-assist 的限额短路线预测）；要开模拟器请用速通模式 --mode speedrun")
    if cfg.mode == SPEEDRUN and args.sim_assist:
        raise SystemExit("--sim-assist 只用于探索模式；速通模式用 --sim / --no-sim 决定是否开放预置模拟器")
    cfg.sim = args.sim
    # 新运行默认关闭（要自配标准模拟器 sim/dist）；续跑沿用原运行
    cfg.sim_assist = (bool(previous["state"].get("sim_assist", False)) if previous else False) \
        if args.sim_assist is None else args.sim_assist
    if cfg.sim_assist and cfg.sim:
        raise SystemExit("限额模拟辅助仅支持容器模式，不能同时开放无限制 --sim")
    if cfg.sim_assist and not (cfg.sim_dir / "celeste-sim").is_file():
        raise SystemExit("限额模拟辅助需要 sim/dist/celeste-sim；可用 --no-sim-assist 关闭")
    if args.stiffness and cfg.mode != EXPLORE:
        raise SystemExit("--stiffness（思考僵直）只用于探索模式")
    cfg.stiffness = (bool(previous["state"].get("stiffness", False)) if previous and args.stiffness is None
                     else bool(args.stiffness)) and cfg.mode == EXPLORE
    cfg.token_drift = bool(previous['state'].get('token_drift', False)) if previous and args.token_drift is None else bool(args.token_drift)
    if cfg.token_drift and cfg.mode != EXPLORE:
        raise SystemExit('--token-drift 只用于探索模式')
    if cfg.token_drift and cfg.stiffness:
        raise SystemExit('Token 推进与按时间思考僵直不能同时开启')
    cfg.formal_thought = (bool(previous["state"].get("formal_thought", False)) if previous and args.formal_thought is None
                          else bool(args.formal_thought))
    cfg.collision_image = (previous["state"].get("collision_image") if previous and args.collision_image is None
                           else args.collision_image)
    cfg.save_context = save_context_choice(previous, args.save_context)
    cfg.pause_limit = bool(args.limit_planning) and not args.free_planning
    cfg.rounds_per_room = max(1, args.rounds_per_room)
    cfg.room_scale = max(1.0, args.room_scale)
    cfg.playback = bool(args.playback)   # 新运行默认关闭；续跑沿用原运行（旧运行没记录时按开）
    cfg.live = bool(args.live)            # 直播模式，默认关
    cfg.hud_mod = (not cfg.live) if args.hud_mod is None else bool(args.hud_mod)   # 游戏内 HUD：不开直播时默认开
    from .tuning import apply as apply_tuning, parse_pairs  # 可调参数：续跑沿用原运行改过的，再叠加这次写的 --tune
    try:
        tuning = dict(previous["state"].get("tuning") or {}) if previous else {}
        tuning.update(parse_pairs(args.tune))
        apply_tuning(cfg, tuning)
    except ValueError as exc:
        raise SystemExit(f"--tune：{exc}") from None
    cfg.live_remind_s = cfg.remind_live_s if cfg.live else cfg.remind_s   # 解说计时：默认直播 10 秒，其余半分钟
    kb_state = previous['state'] if previous else prepared_metadata
    if args.kb_deny is not None:
        cfg.kb_deny = sorted({x.strip().replace("\\", "/") for x in args.kb_deny.split(",") if x.strip()})
    else:
        cfg.kb_deny = list(kb_state.get('kb_deny') or [])
    if args.kb_allow is not None:
        from .kb_access import normalize_allow
        try:
            cfg.kb_allow = normalize_allow(cfg.mode, [x for x in args.kb_allow.split(",")])
        except ValueError as exc:
            raise SystemExit(f"--kb-allow：{exc}") from None
    else:
        cfg.kb_allow = list(kb_state.get('kb_allow') or [])
    cfg.kb_extra = kb_extra_choice(previous, args.kb_extra)
    if cfg.kb_extra and not cfg.kb_extra_dir.is_dir():
        raise SystemExit(f"--kb-extra：找不到目录 {cfg.kb_extra_dir}")
    prepared_profile = prepared_metadata.get('profile')
    use_profile(cfg, previous, args.profile if args.profile is not None else prepared_profile)
    if args.kb_required is not None:
        from .kb_access import normalize_required
        try:
            cfg.kb_required = normalize_required(cfg.mode, json.loads(args.kb_required))
        except ValueError as exc:
            ap.error(f'--kb-required：{exc}')
    elif previous or prepared_metadata:
        cfg.kb_required = dict(kb_state.get('kb_required') or {})
    if prepared_profile is not None and cfg.profile != prepared_profile:
        raise SystemExit('--profile 与准备会话绑定的配置不一致，请沿用原配置或重新准备')
    args.record = args.record is not False  # 默认开启
    cfg.record = args.record
    cfg.celeste_dir = None
    if args.celeste_dir:
        from .gamepaths import is_game_dir
        if not is_game_dir(args.celeste_dir):
            ap.error(f'--celeste-dir：{args.celeste_dir} 里没有 Celeste.exe')
        cfg.celeste_dir = str(Path(args.celeste_dir).resolve())
        # 本进程（以及它启动的工具）找游戏、核对 AI 副本身份、找游戏窗口都按这个目录
        os.environ['CELESTE_DIR'] = cfg.celeste_dir
    if args.record and os.name == 'nt':
        from .lines import other_running
        if busy := other_running(args.bridge_port):
            ap.error(f'{busy[0].label}（桥接 {busy[0].bridge_port}）正在试玩：两条控制线不能同时录像，这次请加 --no-record')
    from .recording import load_config
    cfg.continuous_music = bool(load_config().get("continuous_music", False) if args.continuous_music is None
                               else args.continuous_music)
    if not args.no_agent and adapter.mcp:
        check_provider(cfg.provider_info)
    if adapter.mcp and cfg.third_party and not environment.capabilities.programs and not args.no_agent:
        raise SystemExit("第三方模型提供方只支持容器运行方式")
    if previous:
        state = previous["state"]
        if (args.agent, args.save) != (state["agent"], state["save"]):
            raise SystemExit(f"--resume 的运行是 --agent {state['agent']} --save {state['save']}，与这次给的不一致")
        from .parked_run import parked_summary
        parked = parked_summary(previous['dir'])
        if parked:
            if parked.get('resumed_by'):
                raise SystemExit(f"该挂起已续跑，请从新的运行继续：{parked['resumed_by']}")
            if (args.fresh_session or args.no_agent or cfg.engine != state.get('engine', 'claude')
                    or not state.get('session_id') or state.get('session_pending')):
                raise SystemExit('挂起续跑须用原执行器接回原会话')
            if cfg.save_slot != parked['parked_slot'] or cfg.save != parked['parked_save']:
                raise SystemExit('挂起续跑须使用原存档及槽位')
            cfg._parked_source = previous['dir']
            cfg._parked_needs_release_check = parked.get('game_released') is not True
        cfg.resume_completion_pending = bool(state.get('completion_pending'))
        old_metrics = previous['metrics']
        if old_metrics.get('chapter_time_valid') is False and old_metrics.get('chapter'):
            cfg.resume_practice_map = (old_metrics['chapter'], old_metrics.get('chapter_side') or 'A')
        # 分类事实与当前许可独立。旧记录仍可由原开关或已记录的绕行身份/成绩恢复。
        cfg.resume_detour_classifying = cfg.play_scope not in ('visited', 'map_task') and bool(
            previous['metrics'].get('detour_classifying') or previous['metrics'].get('detour')
            or previous['metrics'].get('detours') or state.get('allow_detour'))
        if cfg.play_scope == 'visited':
            if cfg.save_slot is None or cfg.save_slot != state.get('save_slot'):
                raise SystemExit('已到访地图自由探索续跑须沿用原存档槽位')
            cfg.visited_maps = state.get('visited_maps') if state.get('play_scope') == 'visited' else None
        if cfg.play_scope in ('visited', 'map_task'):
            cfg.plan = cfg.chapters = None
            cfg.chapter = None
            cfg.resume_pending = False
            cfg.resume_segment = None
        else:
            done = len(previous["metrics"].get("splits") or [])
            # 原计划已经全部完成时，--chapters / --segments 追加接下来要玩的部分：同一会话、设置与统计接着算
            from .segments import Piece, chapters_of
            extension = (list(cfg.plan) if args.segments or (args.chapters and cfg.plan) else
                         [Piece(c) for c in cfg.chapters] if args.chapters else None)
            if extension is not None:
                cfg.resume_completion_pending = False
            if extension is not None and args.chapter is not None:
                raise SystemExit("续跑追加章节用 --chapters 或 --segments，不用 --chapter")
            if state.get("plan_pieces"):
                # 按段通关（或运行中改过计划）：按已完成的截数从计划里接着走
                # 每项是 [章节, 起, 止]（A 面；旧运行都是这样）或 [章节, 起, 止, 面]
                pieces = [Piece.from_row(row) for row in state["plan_pieces"]]
                remaining_pieces = ([Piece.from_row(row) for row in state['navigation_remaining']]
                                    if cfg.completion_policy == 'continue' and state.get('navigation_remaining') is not None
                                    else pieces[done:])
                if not remaining_pieces and cfg.completion_policy == 'continue' and extension is None:
                    remaining_pieces = [pieces[-1]]
                    cfg.resume_completion_pending = False
                if extension is not None:
                    if remaining_pieces:
                        raise SystemExit("原运行的计划还没有完成：续跑沿用原计划；要改范围请在运行中用控制台改")
                    pieces, remaining_pieces = pieces + extension, extension
                    cfg._extended_plan = pieces
                if not remaining_pieces:
                    raise SystemExit("这次运行的计划已经全部完成，不需要续跑（要接着玩下一章：加 --chapters 或 --segments）")
                if any(p.side != 'A' for p in pieces):
                    cfg._side_plan = True     # 整个计划里有 B／C 面：剩下的只有 A 面时也按章节＋面区分计划内外
                if any(not p.whole() for p in pieces) and not cfg.checkpoints:
                    cfg.checkpoints = fetch_table(args.bridge_port)
                    if not cfg.checkpoints:
                        raise SystemExit("续跑按段通关的运行需要检查点表（configs/checkpoints.json 或桥接 1.0.6）")
                cfg.plan = remaining_pieces
                cfg.chapters, cfg.chapter = chapters_of(remaining_pieces), remaining_pieces[0].chapter
                cfg.resume_pending = bool(state.get("piece_pending")) and extension is None
                if cfg.completion_policy == 'continue' and not state.get('navigation_remaining') and done >= len(pieces):
                    cfg.resume_pending = False
                # 追加的章节从开头玩：原运行记下的段号是上一章的
                cfg.resume_segment = None if cfg.resume_pending or extension is not None else state.get("segment_index")
                remaining = cfg.chapters
            else:
                remaining = ([int(p[0]) for p in state['navigation_remaining']]
                             if cfg.completion_policy == 'continue' and state.get('navigation_remaining') is not None else
                             state["all_chapters"][done:] if state.get("all_chapters") else [])
                if not remaining and cfg.completion_policy == 'continue' and extension is None and state.get('all_chapters'):
                    remaining = [state['all_chapters'][-1]]
                    cfg.resume_completion_pending = False
                if extension is not None:
                    if remaining:
                        raise SystemExit("原运行的章节还没有全部通关：续跑沿用原计划")
                    if any(not p.whole() for p in extension):
                        raise SystemExit("这次运行没有按段的计划：续跑只能追加整章（--chapters）")
                    remaining = [p.chapter for p in extension]
                    cfg._extended_plan = [Piece(c) for c in state.get("all_chapters") or []] + extension
                    if any(p.side != 'A' for p in extension):
                        cfg.plan = list(extension)      # 追加了 B／C 面：按带面的计划走（只有 A 面时与原来相同）
                if state.get("all_chapters") and not remaining:
                    raise SystemExit("这次运行的章节已经全部通关，不需要续跑（要接着玩下一章：加 --chapters）")
                cfg.chapters = remaining or None
                cfg.chapter = remaining[0] if remaining else None
    if not args.no_speedrun_target:
        cfg.speedrun_target_ticks = args.speedrun_target_ticks
        if cfg.speedrun_target_ticks is None and previous and not (args.chapters or args.segments):
            cfg.speedrun_target_ticks = previous['state'].get('speedrun_target_ticks')
    if cfg.speedrun_target_ticks is not None:
        if type(cfg.speedrun_target_ticks) is not int or not 0 < cfg.speedrun_target_ticks <= 2**63 - 1:
            ap.error('保存的速通时间目标无效')
        from .segments import Piece
        target = cfg.plan or [Piece(ch) for ch in (cfg.chapters or ([cfg.chapter] if cfg.chapter is not None else []))]
        cfg.speedrun_summit_epilogue = target == [Piece(7), Piece(8)]
        if (target == [Piece(8)] and previous and not (args.chapters or args.segments)
                and previous['state'].get('speedrun_summit_epilogue') is True):
            splits = previous['metrics'].get('splits') or []
            if (not splits or splits[-1].get('chapter') != CHAPTER_SIDS[7]
                    or splits[-1].get('side', 'A') != 'A' or type(splits[-1].get('ticks')) is not int
                    or not 0 <= splits[-1]['ticks'] < cfg.speedrun_target_ticks or args.new_recording):
                ap.error('续跑尾声需要已达标的 7A 成绩与原录像')
            cfg.speedrun_summit_epilogue = True
        if (cfg.mode != 'speedrun' or cfg.play_scope != 'chapter' or cfg.completion_policy != 'stop'
                or args.no_agent
                or (not cfg.speedrun_summit_epilogue and (len(target) != 1 or not Piece.of(target[0]).whole()))):
            ap.error('速通时间目标需要单张指定地图的整章速通与通关停止策略')
        if not args.record:
            ap.error('速通时间目标需要允许 Player 开启录像，不能使用 --no-record')
        cfg.speedrun_record_on_demand = True
        cfg.recording_mode = 'continuous'
        if args.play_speed is None:
            cfg.play_speed = previous['state'].get('speedrun_practice_speed', 4) if previous else 4
        from .action_policy import permissions_for
        configure(cfg, permissions_for(cfg).update({'restart_chapter': True, 'return_to_map': True}))
    elif previous and cfg.recording_mode != previous['state'].get('recording_mode', 'continuous') and not args.new_recording:
        raise SystemExit('更改录像组织方式需先收尾旧录像，再显式使用 --new-recording；不会隐式拆分或合并原录像')
    if cfg.completion_policy == 'continue' and cfg.plan:
        from .segments import plan_is_partial
        if plan_is_partial(cfg.plan):
            raise SystemExit('通关后继续目前适用于整章范围；按段计划请使用 stop 完成策略')
    cfg.free_target = bool(args.free_target if args.free_target is not None
                           else (previous['state'].get('free_target', False) if previous else False))
    if cfg.free_target:
        from .segments import Piece
        target = cfg.plan or [Piece(ch) for ch in (cfg.chapters or ([cfg.chapter] if cfg.chapter is not None else []))]
        if (cfg.mode != 'speedrun' or cfg.play_scope != 'chapter' or cfg.completion_policy != 'continue'
                or cfg.speedrun_target_ticks is not None or getattr(cfg, 'map_task', None)
                or getattr(cfg, 'allow_detour', False) or len(target) != 1 or not Piece.of(target[0]).whole()):
            ap.error('--free-target 需要速通模式、单张地图的整章范围与通关后继续（--completion-policy continue），'
                     '不能与时间目标、计划外地图或地图任务合用')
    cfg.console_unlock = bool(args.console_unlock if args.console_unlock is not None
                              else (previous['state'].get('console_unlock', False) if previous else False))
    if cfg.pause_limit and not cfg.sim:
        raise SystemExit("--limit-planning 只用于开模拟器的版本（关模拟器的版本不限制思考与调用）")
    if cfg.sim and not cfg.pause_limit and not (capabilities.programs or cfg.external_player):
        raise SystemExit("直接调用的预置模拟器只能用于容器运行方式（本机运行方式请加 --no-sim，或加 --limit-planning 改用主控限额预测）")
    relay_eligible = (cfg.sim and not cfg.pause_limit and capabilities.needs_container and capabilities.programs
                      and (cfg.sim_dir / 'sim.py').is_file())
    if args.sim_relay is True and not relay_eligible:
        raise SystemExit('--sim-relay 需要不限额速通、容器运行方式和完整的 sim/dist')
    use_relay = (previous['state'].get('sim_relay', False) if previous else True) if args.sim_relay is None else args.sim_relay
    cfg.sim_relay = bool(relay_eligible and use_relay)
    if cfg.sim:
        executable = (cfg.sim_dir / 'celeste-sim') if cfg.pause_limit else environment.simulator_executable(cfg)
        if not executable.is_file():
            raise SystemExit(f"找不到预置模拟器：{executable}（模拟器只在本机，见使用说明的预置模拟器一节；"
                             "没有模拟器时用 --no-sim 运行关模拟器的版本）")
    profile_origin = previous['state'] if previous else prepared_metadata
    if profile_origin:
        from .model_profile import restore_profile
        restore_profile(cfg, profile_origin, explicit_tunes=parse_pairs(args.tune),
                        explicit_autocompact=args.autocompact is not None,
                        changed_save_context=args.save_context is not None and
                        cfg.save_context != bool(profile_origin.get('save_context', False)))
    cfg._machine_settings_origin = machine_origin
    cfg.native_continuation = (args.native_continuation if args.native_continuation is not None
                               else bool(previous and previous['state'].get('native_continuation')))
    if cfg.native_continuation:
        if args.no_agent or cfg.external_player:
            ap.error('--native-continuation 需要由本主控启动并管理执行器')
        if cfg.engine == 'claude':
            if not execution_environment(cfg).capabilities.needs_container:
                ap.error('Claude 原生续轮需要项目容器中的托管 Stop 钩子')
            cfg.image = 'celeste-agent:native-goal-trial'
    if (sys.platform == 'win32' and cfg.engine == 'codex' and not (args.no_agent or cfg.external_player)
            and execution_environment(cfg).local_files and (args.no_hud or args.no_hud_window)):
        ap.error('宿主机独占试玩需要专用 HUD 来交互，请开启 HUD 和 HUD 窗口后重试')
    return cfg, args


def load_previous(path: str, *, inherit_wall_budget=True) -> dict:
    """读出要续跑的那次运行：run_state.json（设置与会话）和 metrics.json（统计）。"""
    from .lines import resume_directory
    run_dir = resume_directory(path)
    try:
        state = load_json(run_dir / "run_state.json")
        metrics = json.loads((run_dir / "metrics.json").read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SystemExit(f"--resume：{run_dir} 里找不到 {Path(exc.filename).name}（只能续跑带 run_state.json 的运行）")
    if inherit_wall_budget:
        import sqlite3
        from .control import RunControl, control_database
        if control_database(run_dir).is_file():
            try:
                budget = RunControl(run_dir).wall_budget_preference()
            except (sqlite3.Error, OSError) as exc:
                raise SystemExit(f'无法读取原运行的控制数据库：{exc}') from exc
            except ValueError as exc:
                raise SystemExit(f'无法读取原运行的实时预算：{exc}。可显式指定 --max-minutes 续跑。') from exc
            if budget is not None:
                state['max_minutes'] = budget
    return {"dir": run_dir, "state": state, "metrics": metrics}


def prompt_override_hashes() -> dict[str, str]:
    """这次用到的提示词本机修改（控制台"提示词"页保存在 local/prompts/ 或配置的 prompts/ 的文件）：文件名 → 内容的 sha256 前 12 位。"""
    import hashlib
    from .prompting import overridden_parts, overrides_dir
    root = overrides_dir()
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest()[:12] for name in overridden_parts()}


def write_run_state(run_dir: Path, cfg: RunConfig, session_id: str | None, previous: dict | None,
                    *, piece_pending: bool | None = None) -> None:
    """记下续跑需要的设置与 Claude Code 会话编号。"""
    all_chapters = previous["state"].get("all_chapters") if previous else (list(cfg.chapters) if cfg.chapters else None)
    if not previous and all_chapters is None and cfg.speedrun_target_ticks is not None and cfg.chapter is not None:
        all_chapters = [cfg.chapter]
    extended = getattr(cfg, "_extended_plan", None)     # 续跑时追加了章节（见 parse_args）
    if extended:
        from .segments import chapters_of
        plan_pieces = [p.row() for p in extended]     # A 面 [章节, 起, 止]，B／C 面另加面
        all_chapters = chapters_of(extended)
    elif previous:
        plan_pieces = previous["state"].get("plan_pieces")
    elif cfg.plan:
        plan_pieces = [p.row() for p in cfg.plan]
    else:
        plan_pieces = None
    if cfg.play_scope == 'visited':
        all_chapters = plan_pieces = None
    state = {"agent": cfg.agent, "save": cfg.save, "save_slot": cfg.save_slot, "cutscene_mode":cfg.cutscene_mode, "action_permissions":cfg.action_permissions, "allow_chapter_reset":cfg.allow_chapter_reset, "allow_detour":bool(getattr(cfg,"allow_detour",False)), "play_scope":cfg.play_scope, "completion_policy":cfg.completion_policy, "visited_maps":cfg.visited_maps, "model": cfg.model, "provider": cfg.provider, "engine": cfg.engine, "requested_model":cfg.model, "mcp_port":cfg.mcp_port,
             "effort": cfg.effort, "max_minutes": cfg.max_minutes, "knowledge_profile": cfg.knowledge_profile,
             "native_continuation": cfg.native_continuation,
             "runtime": cfg.runtime, "pause_limit": cfg.pause_limit, "planning_rules": {"rounds_per_room": cfg.rounds_per_room, "room_scale": cfg.room_scale}, "sim": cfg.sim, "sim_assist": cfg.sim_assist, "stiffness": cfg.stiffness, "token_drift": cfg.token_drift, "formal_thought": cfg.formal_thought, "collision_image": cfg.collision_image, "save_context": cfg.save_context, "autocompact": cfg.autocompact, "live": cfg.live, "live_mode": cfg.live, "mode": cfg.mode, "record": cfg.record, "playback": cfg.playback, "hud_mod": cfg.hud_mod, "all_chapters": all_chapters, "plan_pieces": plan_pieces,
             "piece_pending": (cfg.cutscene_mode == 'agent' and cfg.resume_pending) if piece_pending is None else piece_pending,
             "completion_pending":cfg.resume_completion_pending, "session_id": session_id,
             "tuning": dict(cfg.tuning), "kb_deny": list(cfg.kb_deny), "kb_allow": list(cfg.kb_allow), "kb_extra": cfg.kb_extra, "prompt_overrides": prompt_override_hashes(),
             "resumed_from": str(previous["dir"]) if previous else None,
             "controller_host": os.environ.get("CELESTE_CONTROLLER_HOST"), "controller_pid": os.getpid(),
             "controller_parent_pid": os.getppid(),
             "bridge_port": cfg.bridge_port}
    if getattr(cfg, 'celeste_dir', None):
        state['celeste_dir'] = cfg.celeste_dir
    state['kb_required'] = dict(cfg.kb_required)
    if cfg.environment:
        state['environment'] = cfg.environment
    if cfg.external_player:
        state['external_player'] = cfg.external_player
        state['external_player_wake'] = cfg.external_player_wake
        if cfg.host_retry_token_file:
            state['host_retry_token_file'] = str(cfg.host_retry_token_file)
    from .model_profile import profile_state
    state.update(profile_state(cfg))
    if getattr(cfg, '_machine_settings_origin', None):
        state['machine_settings_origin'] = cfg._machine_settings_origin
    from .segments import Piece
    current_plan = cfg.plan or [Piece(c) for c in (cfg.chapters or ([] if cfg.chapter is None else [cfg.chapter]))]
    if getattr(cfg, 'map_task', None):
        state['map_task'] = cfg.map_task
    state['navigation_remaining'] = [] if cfg.play_scope == 'visited' else [p.row() for p in map(Piece.of,current_plan)]
    state.update({key:getattr(cfg,key) for key in ('recording_mode','freeze_chapter_select','freeze_file_select','freeze_main_menu')})
    state['pause_callback_command'] = cfg.pause_callback_command
    state['finish_callback_command'] = cfg.finish_callback_command
    if cfg.speedrun_target_ticks is not None:
        state['speedrun_target_ticks'] = cfg.speedrun_target_ticks
        if cfg.speedrun_summit_epilogue:
            state['speedrun_summit_epilogue'] = True
        if cfg.speedrun_record_on_demand:
            state['speedrun_record_on_demand'] = True
            state['speedrun_practice_speed'] = cfg.play_speed
    if getattr(cfg, 'sim_relay', False):
        state['sim_relay'] = True
    if cfg.codex_player_login:
        state['codex_player_login'] = True
    if cfg.host_memory_limit_gb is not None:
        state['host_memory_limit_gb'] = cfg.host_memory_limit_gb
    if getattr(cfg, 'free_target', False):
        state['free_target'] = True
    if getattr(cfg, 'console_unlock', False):
        state['console_unlock'] = True
    if getattr(cfg, 'ref_workspaces', None):
        state['ref_workspaces'] = list(cfg.ref_workspaces)
    if getattr(cfg, "profile", "local") != "local":
        state["profile"] = cfg.profile     # 用了配置（--profile）；没记的是本机原有设置，与旧运行相同
    # 接着同一个会话续跑：带上这个会话最近一次送达的规则摘要（见 agent.ClaudeRunner），规则没变时首条不再重复附上
    delivered = ((previous or {}).get("state") or {}).get("rules_delivered")
    if session_id and isinstance(delivered, dict) and delivered.get("session_id") == session_id:
        state["rules_delivered"] = delivered
    write_json(run_dir / "run_state.json", state, indent=2)


def check_provider(info: dict) -> None:
    """未实测的提供方给出提示；经本机网关接入的（例如 GPT）开跑前检查网关在不在运行。"""
    from .config import provider_key_var
    if info.get("base_url"):
        provider_key_var(info)          # key_var 写错时开跑前就停，不等到容器里认证失败
    status = str(info.get("status") or "ready")
    if status != "ready":
        print(f"[run] 注意：模型提供方 {info.get('label') or info.get('name')} {status}", flush=True)
    url = info.get("gateway_check")
    if url:
        import urllib.request  # noqa: WPS433
        try:
            with urllib.request.urlopen(url, timeout=5):
                pass
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"连不上 {info.get('name')} 的接口转换网关（{url}）：{exc}。先在本机启动这个网关（地址见平台配置的 gateway_check）")


def make_run_dir(agent: str, *, publish=True, bridge_port=47774, hud_port: int | None = None,
                 publication=None) -> Path:
    started = datetime.now()
    for second in range(60):
        stamp = (started + timedelta(seconds=second)).strftime('%Y%m%d-%H%M%S')
        run_dir = REPO_ROOT / 'runs' / agent / stamp
        try:
            run_dir.mkdir(parents=True)
        except FileExistsError:
            continue
        break
    else:
        raise RuntimeError('无法为本次试玩分配独立运行目录')
    if hud_port is not None:
        write_json(run_dir / 'hud_endpoint.json', {'port': hud_port})
    from .lines import identify_run, publish_latest
    if publish:
        previous = publish_latest(run_dir, bridge_port, root=REPO_ROOT)
        if publication is not None:
            publication.update(previous)
    else:
        identify_run(run_dir, bridge_port)
    return run_dir


def startup_step_options(client, cfg):
    """Bind visited permissions from native save facts before any entry input."""
    from .action_policy import step_options
    if getattr(cfg, 'map_task', None):
        return step_options(cfg, slot=cfg.save_slot, departure=True)
    if getattr(cfg, 'play_scope', 'chapter') != 'visited':
        return step_options(cfg, departure=True)
    if type(cfg.save_slot) is not int or cfg.save_slot < 0:
        raise ValueError('自由探索载入须明确指定存档槽位；未发送输入')
    from .free_roam import validate_maps
    if cfg.visited_maps is None:
        obs = client.call('observe', image=False, entities=False, tiles=False)['obs']
        save = obs.get('save') or {}
        candidate = (save if save.get('slot') == cfg.save_slot and save.get('name') == cfg.save else
                     next((row for row in (obs.get('menu') or {}).get('slots', [])
                           if row.get('fileSlot') == cfg.save_slot and row.get('name') == cfg.save
                           and row.get('exists') is True), None))
        if candidate is not None and candidate.get('visited_maps') is not None:
            cfg.visited_maps = validate_maps(candidate['visited_maps'])
    maps = [] if cfg.visited_maps is None else cfg.visited_maps
    return step_options(cfg, maps=maps, slot=cfg.save_slot, departure=True)


def enter_save(cfg: RunConfig, recorder: Recorder | None = None, *, player=True) -> None:
    """菜单宏进入存档。录制时开局也录进去：先（不录、快进）退回选档页，从那里开始录制，
    再按正常速度选存档、进地图、选章节、进关卡、用暂停菜单跳过开场剧情。"""
    from tools.enter_save import enter_save as macro, load_save_and_freeze, to_file_select  # noqa: WPS433（延迟导入，避免 --help 时连接游戏）
    from tools.bridge_client import BridgeClient
    from .chapter_recording import ChapterRecording

    if (recorder is not None and getattr(cfg, 'recording_mode', 'continuous') == 'chapter'
            and not isinstance(recorder, ChapterRecording)):
        # Every chapter-mode caller must hand over the playlist owner; a bare
        # Recorder would bypass rotation and fail after capture already started.
        raise RecordingError('分章录制对象未接入分章清单；未连接游戏或发送菜单输入')
    let_player_navigate = (player and cfg.cutscene_mode == 'agent'
                           and getattr(cfg, 'allow_detour', False) and first_side(cfg) != 'A')
    if let_player_navigate and cfg.save_slot is None:
        from .saves import inventory
        slots = [save['slot'] for save in inventory() if save['name'] == cfg.save]
        if len(slots) != 1:
            raise ValueError('请选择具体存档槽位并刷新列表')
        cfg.save_slot = slots[0]
    client = BridgeClient(port=cfg.bridge_port, timeout=120)
    client.startup_owner_check = getattr(cfg, '_startup_owner_check', None)
    # Startup navigation is explicitly requested by the user, before the agent
    # owns this connection. Allow leaving a previously loaded map to enter the
    # selected save; the runtime session installs its own stricter policy.
    client.step_options = lambda: startup_step_options(client, cfg)
    from .chapter_recording import menu_options
    if (target_ticks := getattr(cfg, 'speedrun_target_ticks', None)) is not None:
        from .speedrun_goal import require_capture_bridge
        try:
            require_capture_bridge(cfg, client.call('hello'))
        except BaseException:
            client.close()
            raise
    if getattr(cfg, 'play_scope', 'chapter') == 'visited' and client.call('hello').get('map_entry_set') is not True:
        client.close()
        raise RuntimeError('已到访地图自由探索需要支持地图集合门禁的新版桥接；未发送游戏输入')
    task = getattr(cfg, '_map_task_runtime', None)
    client.call('activate', **menu_options(cfg), **({'map_task': task.admission()} if task else {}))
    def navigate(**options):
        if task or getattr(cfg, 'play_scope', 'chapter') == 'visited' or let_player_navigate:
            return load_save_and_freeze(client, cfg.save, save_slot=cfg.save_slot, **options)
        # 计划里有 B／C 面时明确给出第一截的面：菜单宏在面板里选面、从开头进入并核对面（只有 A 面时与原来相同）
        from .segments import plan_has_sides
        sided = {'side': first_side(cfg)} if plan_has_sides(cfg.plan) else {}
        return macro(client, cfg.save, chapter=cfg.chapter, checkpoint=first_checkpoint(cfg),
                     create_if_missing=cfg.create_save, save_slot=cfg.save_slot,
                     cutscene_mode=cfg.cutscene_mode, **sided, **options)
    try:
        t0 = time.monotonic()
        if recorder is not None and recorder.started:
            # Recovery already owns a fresh physical chunk of the original
            # logical recording. Do not navigate backwards or send start again.
            recorder.call = client.call
            if getattr(cfg,'recording_mode','continuous') == 'chapter':
                client.before_step = recorder.before_step
            obs = navigate(menu_speed=1)
        elif recorder is not None:
            if not task:
                to_file_select(client, target_save=cfg.save if cfg.chapter is not None and not cfg.create_save else None,
                               target_slot=cfg.save_slot)
            recorder.call = client.call
            recorder.start()
            if getattr(cfg,'recording_mode','continuous') == 'chapter':
                client.before_step = recorder.before_step
            if getattr(cfg,'recording_mode','continuous') == 'chapter':
                print("[record] 分章采集已准备：排除选档与选章，从章节第一帧开始录制", flush=True)
            else:
                print("[record] 从选档页开始连续录制：选存档、进章节、跳过开场都按正常速度录进录像", flush=True)
            obs = navigate(menu_speed=1)
        else:
            # 保留的原录制已经在写；菜单宏同样按正常速度推进，不再发送 record start。
            resume_options = {'menu_speed': 1} if getattr(cfg, '_recording_resume_manifest', None) else {}
            obs = navigate(**resume_options)
        cfg.save_slot = (obs.get('save') or {}).get('slot', cfg.save_slot)
        print(f"[run] 已进入存档 {cfg.save}：{(obs.get('level') or {}).get('sid',obs.get('scene'))} 房间 {(obs.get('level') or {}).get('room','—')}"
              f"（菜单宏用时 {time.monotonic() - t0:.1f} 秒）", flush=True)
    except BaseException:
        cfg._keep_frozen = True
        try:
            if recorder is not None and recorder.started:
                recorder.stop()
        except Exception as exc:
            print(f'[record] 菜单导航失败后的录像收尾也失败：{exc}；保留游戏状态', flush=True)
        raise
    finally:
        client.close()


def ensure_obs() -> bool:
    """OBS 录屏开着时调用：OBS 没在运行就用专用的配置文件与场景集合启动它（最小化到托盘，等锁步插件连上桥接），
    返回 True 表示是主控启动的（结束时由主控关掉）；OBS 已经在运行就直接用，返回 False。
    建了私有 OBS（tools/obs_setup.py private）时只认、只启动它，你自己的 OBS 开着不影响。"""
    from tools import obs_setup  # noqa: WPS433（延迟导入：不录屏时不碰 OBS）
    if obs_setup.obs_running():
        if problem := obs_setup.capture_mismatch(obs_setup.load_config()):
            raise SystemExit(problem + "。未开始录制或进档")
        print(f"[record] {obs_setup.label()} 已经在运行，沿用当前场景；结束时不关闭", flush=True)
        return False
    try:
        obs_dir = obs_setup.find_obs_dir(None)
    except SystemExit as exc:
        raise SystemExit(f"{exc}。不录屏时加 --no-record") from None
    print(f"[record] 启动 {obs_setup.label()}（专用配置文件与场景集合，最小化到托盘）…", flush=True)
    obs_setup.launch(obs_setup.load_config(), obs_dir, minimized=True)
    return True


def close_obs() -> None:
    """关掉主控启动的 OBS，并把 OBS 下次打开时选中的配置还原成原来的。此时录制已经收尾（成片与纯享版已写好），
    正常关闭 30 秒内没有退出（最小化到托盘的 OBS 有时不响应）就强制结束。"""
    from tools import obs_setup  # noqa: WPS433
    try:
        obs_setup.stop(wait=30.0, force=True)
    except SystemExit as exc:
        print(f"[record] {exc}", flush=True)


def start_mod_hud(cfg: RunConfig, run_dir: Path):
    """游戏内 HUD（--hud-mod）：从开局录制到录像收尾一直显示，读的是这次运行的 metrics.json 与公开解说历史。"""
    if not getattr(cfg, "hud_mod", False):
        return None
    try:
        from overlay.modhud import ModHud  # noqa: WPS433
        hud = ModHud(run_dir, bridge_port=cfg.bridge_port, log=lambda m: print(m, flush=True))
        hud.start()
    except Exception as exc:  # noqa: BLE001（HUD 起不来不影响运行）
        print(f"[run] 游戏内 HUD 启动失败：{exc}", flush=True)
        return None
    print("[run] HUD 以 MOD 形式显示在游戏画面右上角（--no-hud-mod 改用网页 HUD）", flush=True)
    return hud


def write_placeholder_metrics(run_dir: Path, cfg: RunConfig) -> None:
    """开局录制期间 HUD 显示的内容：名字、推理强度与"等待"，计时都是 0（主控接管后由 Metrics 接着写）。"""
    now = time.time()
    data = {"agent": cfg.agent, "model": cfg.model, "effort": cfg.effort, "status": "starting", "started_wall": 0.0,
            "budget_s": cfg.budget_seconds, "chapter": "", "room": "", "thought": "", "written_wall": now,
            "phase_since_wall": now, "thinking_since_wall": now, "hud_mod": bool(getattr(cfg, "hud_mod", False)),
            "formal_only": bool(getattr(cfg, "formal_thought", False))}
    (run_dir / "metrics.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def use_profile(cfg: RunConfig, previous: dict | None, flag: str | None) -> None:
    """这次用哪份配置：命令行写了就按命令行；续跑沿用原运行（没记配置的旧运行是本机原有设置）；新运行默认本机原有设置。
    提示词修改、个人追加要求在这个进程里都从这份配置读；有知识库修改时挂给智能体的 /kb 合并它。"""
    from . import profiles
    pid = flag.strip() if flag is not None and flag.strip() else profiles.state_profile(previous["state"] if previous else None)
    try:
        profiles.activate(pid)
    except ValueError as exc:
        raise SystemExit(f"--profile：{exc}") from None
    cfg.profile = pid
    cfg.kb_overlay = profiles.kb_overlay_for(pid)
    if pid != profiles.LEGACY:
        print(f"[run] 配置：{profiles.meta(pid)['name']}（{pid}）", flush=True)


def kb_extra_choice(previous: dict | None, flag: str | None) -> str:
    """本机追加资料的目录：命令行写了就按命令行（空字符串表示取消）；续跑沿用原运行记下的目录；新运行默认不追加。"""
    if flag is not None:
        return Path(flag.strip()).as_posix() if flag.strip() else ""
    if previous:
        return str(previous["state"].get("kb_extra") or "")
    return ""


def save_context_choice(previous: dict | None, flag: bool | None) -> bool:
    """节省上下文开不开：命令行写了就按命令行；新运行默认开；续跑沿用原运行记下的设置，没记过的旧运行按关
    （免得章节中途换了 act 返回的格式；追加下一章时显式加 --save-context）。"""
    if flag is not None:
        return bool(flag)
    if previous:
        return bool(previous["state"].get("save_context", False))
    return True


def check_resume_position(cfg: RunConfig) -> bool:
    """续跑前看游戏停在哪里。返回 True：游戏就停在要续跑的章节里，直接接着玩；返回 False：要用菜单宏进入
    （中断发生在两章或两截之间、游戏重启过、还没载入存档或在别的存档的菜单里），由调用方像新开一局那样进入，
    开了录屏时这段也从选档页开始录进录像。关卡里是别的存档或别的章节时报错，不替你离开那个关卡。"""
    from tools.bridge_client import BridgeClient
    from tools.enter_save import load_save_and_freeze
    from .action_policy import controller_navigation
    from .segments import Piece

    client = BridgeClient(port=cfg.bridge_port, timeout=120)
    client.startup_owner_check = getattr(cfg, '_startup_owner_check', None)
    def load_selected_save():
        if cfg.play_scope == 'visited':
            client.step_options = lambda: startup_step_options(client, cfg)
            return load_save_and_freeze(client, cfg.save, save_slot=cfg.save_slot)
        with controller_navigation(client, cfg, slot=cfg.save_slot):
            return load_save_and_freeze(client, cfg.save, save_slot=cfg.save_slot)

    try:
        if cfg.play_scope == 'visited' and client.call('hello').get('map_entry_set') is not True:
            raise SystemExit('已到访地图自由探索需要支持地图集合门禁的新版桥接；未发送游戏输入')
        obs = client.call("observe", image=False, entities=False, tiles=False)["obs"]
        if getattr(cfg, 'map_task', None):
            save = obs.get('save') or {}
            return (save.get('name'), save.get('slot')) == (cfg.save, cfg.save_slot)
        if getattr(cfg, '_parked_source', None):
            from .parked_run import stable_menu
            save = obs.get('save') or {}
            if obs.get('scene') == 'Level' and (save.get('name'), save.get('slot')) == (cfg.save, cfg.save_slot):
                return True  # A previous attempt may have loaded this slot before the model failed.
            if not stable_menu(obs):
                raise SystemExit('挂起续跑须从稳定的游戏菜单恢复，请先明确保存退出当前试玩')
            load_selected_save()
            return True
        # A saved native Session may resume directly into its Level. Do not turn
        # "load this save" into "leave that Level to reach chapter select".
        if cfg.chapter is None and obs.get('scene') == 'Overworld' and (
                (obs.get('save') or {}).get('name') != cfg.save or
                (cfg.save_slot is not None and (obs.get('save') or {}).get('slot') != cfg.save_slot) or
                (obs.get('menu') or {}).get('current') not in {'OuiChapterSelect', 'OuiChapterPanel'}):
            obs = load_selected_save()
        save = (obs.get("save") or {}).get("name")
        right_save = save == cfg.save and (cfg.save_slot is None or (obs.get('save') or {}).get('slot') == cfg.save_slot)
        sid = (obs.get("level") or {}).get("sid")
        want = CHAPTER_SIDS.get(cfg.chapter) if cfg.chapter is not None else sid
        if right_save and summit_epilogue_source(obs) and (
                (want == CHAPTER_SIDS[7] and first_side(cfg) == 'A')
                or (cfg.resume_pending and want == CHAPTER_SIDS[8] and first_side(cfg) == 'A')):
            return True
        if cfg.resume_pending:
            if cfg.cutscene_mode == 'agent' and right_save:
                return True  # retain agent-owned navigation, including the previous chapter's menu
            # 上次在两截之间中断（这一截已完成、还没换过去）：先进入下一截的起点
            print(f"[run] 续跑：上次停在两截之间，进入{chapter_name_by_id(cfg.chapter, first_side(cfg))}第 {first_checkpoint(cfg)} 个检查点", flush=True)
            if obs.get("scene") == "Level" and not right_save:
                raise SystemExit(f"游戏当前在存档 {save!r} 的关卡里，不是 {cfg.save!r}：先退出那个关卡再续跑")
            return False
        if obs.get("scene") == "Level":
            if not right_save:
                raise SystemExit(f"游戏当前在存档 {save!r} 的关卡里，不是 {cfg.save!r}：先退出那个关卡再续跑")
            # 开了计划外地图时可以停在别的官方地图里续跑（主控连上后按实际地图记为计划外，计划不变）
            from .detour import classifying
            if sid != want and cfg.play_scope != 'visited' and not classifying(cfg):
                raise SystemExit(f"游戏当前在 {chapter_name(sid)}，续跑的章节是 {chapter_name(want)}：请确认 --resume 的目录")
            print(f"[run] 续跑：游戏停在 {chapter_name(sid)} 房间 {(obs.get('level') or {}).get('room')}", flush=True)
            return True
        from tools.cutscene import story_pending
        if cfg.cutscene_mode == 'agent' and right_save and story_pending(obs):
            return True
        if cfg.cutscene_mode == 'agent' and right_save and obs.get('scene') == 'Overworld' and (obs.get('menu') or {}).get('current') in {'OuiChapterSelect','OuiChapterPanel'}:
            return True
        if cfg.cutscene_mode == 'agent' and right_save and cfg.resume_completion_pending and obs.get('scene') in {'AreaComplete','LevelExit','OverworldLoader','Overworld'}:
            return True
        if (right_save and cfg.speedrun_target_ticks is not None and
                (obs.get('scene') in {'AreaComplete', 'LevelExit', 'OverworldLoader'}
                 or (obs.get('scene') == 'Overworld'
                     and (obs.get('menu') or {}).get('current') in {'OuiChapterSelect', 'OuiChapterPanel'}))):
            return True  # 保留原生结算／选章，交给 Player 继续操作。
        completion = obs.get('completion') or {}
        if (right_save and cfg.mode == 'speedrun' and cfg.play_scope != 'visited'
                and (not cfg.plan or Piece.of(cfg.plan[0]).whole())):
            target = (want, first_side(cfg))
            if ((completion.get('sid'), completion.get('side')) == target
                    and completion.get('chapterTimeValid') is False):
                return True
            if (not completion and cfg.resume_practice_map == target
                    and (obs.get('scene') in {'LevelExit', 'OverworldLoader'}
                         or (obs.get('scene') == 'Overworld'
                             and (obs.get('menu') or {}).get('current') in {'OuiChapterSelect', 'OuiChapterPanel'}))):
                return True  # 灰计时结算由 Player 操作，续跑不代按选章。
        from .detour import classifying
        if (cfg.cutscene_mode == 'agent' and right_save and classifying(cfg) and cfg.play_scope != 'visited'
                and obs.get('scene') == 'AreaComplete' and completion.get('sid')
                and (completion.get('sid'), completion.get('side') or 'A') != (want, first_side(cfg))):
            return True   # 停在计划外地图的结算：agent 自己确认，主控连上后按实际地图记为计划外（计划章节自己的结算走原来的路）
        if cfg.chapter is None:
            raise SystemExit(f"游戏当前不在关卡里（{obs.get('scene')}），无法续跑")
        print(f"[run] 续跑：游戏在 {obs.get('scene')}（存档 {save!r}），用菜单宏进入{cfg.save} 的"
              f"{chapter_name_by_id(cfg.chapter, first_side(cfg))}", flush=True)
        return False
    except BaseException:
        # This connection either only observed an existing state, or performed
        # native loading. Neither failure authorizes unfreezing that state.
        cfg._keep_frozen = True
        raise
    finally:
        client.close()


def first_side(cfg: RunConfig) -> str:
    """计划里第一截的面（没有带面的计划时为 A 面）。"""
    return cfg.plan[0].side if cfg.plan else 'A'


def first_checkpoint(cfg: RunConfig) -> int:
    """计划里第一截的起点检查点（整章或没有按段通关时为 0 = 章节开头）。"""
    return cfg.plan[0].start if cfg.plan else 0


def backup_save(obs: dict, run_dir: Path) -> None:
    """开跑前把当前存档的全部文件（N.celeste 与 Everest 的 N-modsave-*、N-modsession-*、N-modsavedata）
    复制到本次运行的目录，出问题时可以手动还原。"""
    path = (obs.get("save") or {}).get("file")
    if not path:
        print("[run] 提示：桥接没有报告存档文件的位置（桥接 0.10.2 以上才有），跳过存档备份", flush=True)
        return
    src = Path(path)
    dest = run_dir / "save_backup"
    copied = []
    candidates = [src, *sorted(src.parent.glob(f"{src.stem}-*{src.suffix}"))] if src.parent.is_dir() else [src]
    for candidate in candidates:
        if candidate.is_file():
            dest.mkdir(exist_ok=True)
            shutil.copy2(candidate, dest / candidate.name)
            copied.append(candidate.name)
    print(f"[run] 已备份存档 {len(copied)} 个文件（{src.name} 等）→ {dest}" if copied
          else "[run] 提示：存档文件还不存在，跳过备份", flush=True)


def start_hud_window(port: int, run_dir: Path, *, private=False) -> subprocess.Popen | None:
    """在屏幕上打开网页 HUD 的独立窗口（只在 Windows；overlay/window.py）：无边框，可拖动、缩放、切换置顶，关闭后留在托盘。
    录像里的网页 HUD 来自 OBS 的浏览器源，与它无关；OBS 的游戏采集也采不到这个窗口，所以录像里不会出现两份。"""
    if sys.platform != "win32":
        return None
    from overlay.hud_startup import find_hud_window, run_hud_url

    if not private and find_hud_window():
        print("[run] 置顶 HUD 窗口已经开着，沿用", flush=True)
        return None
    if importlib.util.find_spec("webview") is None:
        print("[run] 提示：没装 pywebview，不打开置顶 HUD 窗口（.venv 里 pip install -r requirements.txt）", flush=True)
        return None
    if not private and not run_hud_url(port, run_dir):
        print(f"[run] 端口 {port} 没有显示本次运行的 HUD 服务，未打开置顶窗口。", flush=True)
        return None
    command = [sys.executable, '-m', 'overlay.window']
    with (run_dir / 'hud_window.log').open('ab') as log:
        if private:
            command += ['--url', f'http://127.0.0.1:{port}/hud', '--private-control']
            proc = subprocess.Popen(command, cwd=REPO_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=log, encoding='utf-8', creationflags=0x08000000)
        else:
            proc = subprocess.Popen(command, cwd=REPO_ROOT, stdout=log, stderr=subprocess.STDOUT,
                                    creationflags=0x08000000)
    if private:
        from overlay.player_control_pipe import serve
        proc.control_ready = threading.Event()
        proc.control_restored = threading.Event()
        proc.control_reader = threading.Thread(target=serve, args=(run_dir, proc.stdout, proc.stdin,
                                                                  proc.control_ready, proc.control_restored),
                                               name='private-player-hud', daemon=True)
        proc.control_reader.start()
    print("[run] 已打开 HUD 窗口（--no-hud-window 关闭）", flush=True)
    return proc


def stop_hud_window(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    if worker := getattr(proc, 'control_reader', None):
        worker.join(timeout=6)
        proc.stdin.close()
        proc.stdout.close()


async def _finish_hud_cleanup(cleanup):
    task = asyncio.create_task(cleanup)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


class PrivateHudWindow:
    """Keep the private service and launcher address across window exits."""

    def __init__(self, port, run_dir, launcher):
        self.port, self.run_dir, self.launcher = port, run_dir, launcher
        self.process = None

    async def open(self):
        self.process = start_hud_window(self.port, self.run_dir, private=True)
        process = self.process
        deadline = time.monotonic() + 18
        while process is not None and process.poll() is None:
            if process.control_ready.is_set():
                return
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(.05)
        raise RuntimeError('专用 HUD 未就绪，详见 hud_window.log。')

    async def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        await _finish_hud_cleanup(asyncio.to_thread(stop_hud_window, process))

    async def stop(self, watcher):
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await self.close()

    async def watch(self):
        from overlay.hud_startup import PRIVATE_HUD_WINDOW, request_existing_hud
        pending = signalled = False
        while True:
            await asyncio.sleep(.25)
            try:
                process = self.process
                if process is not None:
                    if process.poll() is not None:
                        await self.close()
                    # A final acknowledgement can arrive while the reader is being joined.
                    if process.control_restored.is_set():
                        pending = False
                if (not pending or not signalled) and self.launcher.wake_requested():
                    pending = True
                    signalled = False
                    if self.process is not None:
                        self.process.control_restored.clear()
                        signalled = request_existing_hud(PRIVATE_HUD_WINDOW)
                if pending and self.process is None:
                    pending = False
                    # Opening a new window also serves any clicks already waiting.
                    self.launcher.wake_requested()
                    try:
                        await self.open()
                    except (OSError, RuntimeError):
                        await self.close()
                        raise
            except (OSError, RuntimeError) as error:
                print(f'[run] 专用 HUD 启动或恢复失败：{error}', flush=True)


def port_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


async def run_async(cfg: RunConfig, args: argparse.Namespace, run_dir: Path, token: str | None,
                    previous: dict | None = None, recorder: Recorder | None = None, *, open_game=None) -> dict:
    study = None
    if workspace_capabilities(cfg).workspace_read and not args.no_agent:
        from .kb_access import prepare_view
        prepare_view(cfg)        # 有不给看的文件或本机追加资料时，同步合并后的副本（挂进容器 /kb）
    if cfg.study and workspace_capabilities(cfg).workspace_read and not (args.no_agent or cfg.external_player):
        from .sim_mode import sim_readme
        study = KbStudy(cfg.kb_dir, cfg.study_minutes, sim_readme(cfg), required=cfg.kb_required)
        if not study.has_reference and cfg.knowledge_profile == "full":
            print("[run] 提示：kb/reference/ 不存在，准备阶段只读知识库本身（见使用说明 2.5 节生成参考资料原文）", flush=True)
    prepared = None
    if args.prepared:
        from .prepared import load_preparation
        prepared = load_preparation(args.prepared, cfg, study)
    metrics = Metrics(run_dir / "metrics.json", cfg.agent, cfg.model, cfg.effort, cfg.budget_seconds,
                      study=study is not None)
    if prepared:
        metrics.kb_finished()
        metrics.update(kb_progress=1.0, study_s=prepared["metrics"].get("study_s", 0),
                       tool_calls=prepared["metrics"].get("tool_calls", 0),
                       compactions=prepared["metrics"].get("compactions", 0))
    if previous:
        metrics.restore(previous["metrics"], str(previous["dir"]))
    if open_game is not None:
        metrics.pause(status='starting', since=metrics._t0)
    if getattr(cfg, '_private_player_control', False):
        (run_dir / 'private_hud_control').touch()
    metrics.update(formal_only=bool(cfg.formal_thought))   # 开局录制与续跑进入关卡期间，游戏内 HUD 就按开关显示
    if not args.no_hud:
        from overlay.server import start_in_thread  # noqa: WPS433
        hud = start_in_thread(args.hud_port)
        print(f"[run] HUD：http://127.0.0.1:{args.hud_port}/hud"
              + ("" if hud else "（已在运行，沿用）"), flush=True)
    hud_window = None
    private_hud = None
    private_window = private_launcher = private_watch = None
    try:
        if not (args.no_hud or args.no_hud_window):
            if getattr(cfg, '_private_player_control', False):
                from overlay.hud_startup import PRIVATE_HUD_LAUNCH, HudInstance
                private_hud = start_in_thread(0, pinned=run_dir)
                if private_hud is None:
                    raise RuntimeError('无法启动本次试玩的专用 HUD。')
                private_launcher = HudInstance(scope=PRIVATE_HUD_LAUNCH)
                if not private_launcher.is_owner:
                    raise RuntimeError('已有主控占用专用 HUD，未开始模型轮次、计时或游戏。')
                private_window = PrivateHudWindow(private_hud.server_port, run_dir, private_launcher)
                await private_window.open()
                private_watch = asyncio.create_task(private_window.watch())
            elif not cfg.hud_mod:
                hud_window = start_hud_window(args.hud_port, run_dir)
        return await _run_session(cfg, args, run_dir, token, previous, study, metrics, recorder, prepared,
                                  **({'open_game': open_game} if open_game is not None else {}))
    finally:
        try:
            if private_window is not None:
                await _finish_hud_cleanup(private_window.stop(private_watch))
            else:
                stop_hud_window(hud_window)
        finally:
            if private_launcher is not None:
                private_launcher.close()
            if private_hud is not None:
                private_hud.shutdown()
                private_hud.server_close()


async def _run_session(cfg: RunConfig, args: argparse.Namespace, run_dir: Path, token: str | None,
                       previous: dict | None, study: KbStudy | None, metrics: Metrics,
                       recorder: Recorder | None = None, prepared: dict | None = None, *, open_game=None) -> dict:
    if previous and not getattr(cfg, 'map_task', None) and getattr(args, 'initial_goal', None) is None and (previous['dir'] / 'goal.json').exists():
        previous_goal = json.loads((previous["dir"] / "goal.json").read_text(encoding="utf-8"))
        if not previous_goal.get("reached") and not previous_goal.get("completion_report"):
            shutil.copy2(previous["dir"] / "goal.json", run_dir / "goal.json")
    if previous and (previous["dir"] / "sim_energy.json").exists():
        shutil.copy2(previous["dir"] / "sim_energy.json", run_dir / "sim_energy.json")
    if previous:
        from .sim_assist import inherit_leftovers
        inherit_leftovers(previous['dir'], run_dir / 'sim_private')
    session = (GameSession(cfg, run_dir, metrics) if open_game is None
               else GameSession(cfg, run_dir, metrics, prepare_workspace=False))
    result = None
    try:
        result = await _run_connected_session(cfg,args,run_dir,token,previous,study,metrics,recorder,prepared,session,
                                              **({'open_game': open_game} if open_game is not None else {}))
        return result
    finally:
        # 即使连接、后台初始化或其他清理失败，也必须通过自己的连接解除接管。
        # 例外：显式中断，以及 Claude 原有的提前退出策略保留接管，可 --resume 接着玩。
        # 由桥接按场景决定是否冻结（见 _keeps_game_frozen）。
        had_connection = getattr(session,'client',None) is not None
        keep = bool(getattr(cfg, '_keep_frozen', False)) and had_connection
        try:
            session.close(release=not keep)
        except BaseException:
            if had_connection and not keep:
                from .parked_run import note_release
                cfg._parked_release_pending = note_release(run_dir, released=False)
            raise
        if cfg is not None:
            cfg._game_released = had_connection and not keep
        # Ctrl+C 时 _run_connected_session 在自己的 finally 里写了 summary.json 但没有返回值：从文件补上，
        # 否则续跑时以为上次交还了控制（_previous_kept_frozen）
        final = result
        if final is None and (run_dir / 'summary.json').exists():
            try:
                final = json.loads((run_dir / 'summary.json').read_text(encoding='utf-8'))
            except (OSError, ValueError):
                final = None
        if final is not None:
            if getattr(cfg, '_ownership_refused', False):
                if previous:
                    final['game_released'] = not _previous_kept_frozen(previous)
            else:
                final['game_released'] = not keep
            if final.get('parked') and (keep or not had_connection):
                final.pop('parked', None)
            write_json(run_dir / 'summary.json', final)
        if getattr(cfg, '_ownership_refused', False):
            print('[run] 未接管游戏，原运行状态未改动', flush=True)
        elif keep:
            print('[run] 游戏保持冻结在当前帧（章节计时不走）：可以用 --resume 续跑；'
                  '不续跑时在控制台交还游戏控制'
                  + ('，先收尾保留的录像' if getattr(cfg, '_recording_retained', False) else ''), flush=True)
        else:
            print('[run] 已交还游戏控制，游戏恢复正常运行',flush=True)


def _previous_kept_frozen(previous: dict) -> bool:
    """续跑的那次运行结束时有没有让游戏保持冻结（summary.json 的 game_released 为 False）。"""
    try:
        summary = json.loads((previous["dir"] / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (previous.get("state") or {}).get("engine", "claude") == "claude"
    return summary.get("game_released") is False


def _shutdown_mode(cfg, args, session, *, interrupted=False, model_failed=False):
    """An automatic goal ends capture while retaining the game's freeze gate.

    Explicit interruption/model failure/legacy Claude early exit retains capture;
    ordinary user stop and natural completion still return manual control.
    """
    if args.no_agent and not getattr(cfg, 'external_player', None):
        return 'release'
    if (session.done and getattr(session, 'summit_credits_finished', False)
            and not getattr(session, 'summit_epilogue_entered', False)):
        return 'freeze'
    goals = getattr(session, 'goals', None)
    if goals is not None and not goals.immediate and goals.snapshot().get('reached') is True:
        return 'freeze'
    if (interrupted or model_failed or getattr(cfg, 'engine', 'claude') == 'claude') and not session.done:
        return 'retain'
    return 'release'


async def _run_connected_session(cfg, args, run_dir, token, previous, study, metrics, recorder, prepared, session,
                                 *, open_game=None):
    playback = live = runner = http_context = None
    primary = None
    reason = "中断"
    runner_started = False
    saved_recording = getattr(cfg, '_recording_resume_manifest', None)
    deferred_recording = getattr(cfg, 'speedrun_record_on_demand', False)

    def create_recorder():
        owner = Recorder(session.bridge_call,
                         options_from(run_dir, args.ffmpeg, args.record_video_args, args.audio_offset_ms,
                                      args.record_marker, continuous_music=cfg.continuous_music),
                         log=lambda m: print(m, flush=True))
        owner.bind_run(run_dir)
        return owner

    def start_speedrun_recording(before_request):
        nonlocal recorder
        try:
            cfg._speedrun_obs_launched = ensure_obs() or getattr(cfg, '_speedrun_obs_launched', False)
        except SystemExit as exc:
            raise RecordingError(str(exc)) from exc
        owner = create_recorder()
        try:
            owner.start(before_request=before_request)
        except Exception as exc:
            if owner._recovery_start is not None or owner.started:
                cfg._keep_frozen = cfg._recording_retained = True
                session.speedrun_recording_uncertain = True
                from .control import RunControl
                RunControl(run_dir).enqueue('pause', json.dumps({'pause_fault': {
                    'category': 'recording', 'reason': str(exc)}}, ensure_ascii=False))
                raise RecordingHalt('开录结果未就绪。游戏保持冻结，保留录像交接；请正常续跑以核验原请求。') from exc
            raise
        recorder = owner
        session.before_advance = recording_guard(owner, run_dir)

    def verify_speedrun_capture():
        if recorder is None or not recorder.started:
            return False
        try:
            return recorder.segment_failed() is None
        except (RecordingError, OSError, RuntimeError):
            return False

    if deferred_recording:
        session.open_speedrun_recording = start_speedrun_recording
        session.verify_speedrun_capture = verify_speedrun_capture

    def make_runner(container, server, *, playback=None):
        from .runtimes import runtime
        note = opening_note(cfg, previous, resumed_session, getattr(args, 'note_text', None),
                            include_rules=cfg.engine != 'claude')
        # Rebinding the tool port can rebuild the same workspace without changing its login.
        preflight = getattr(args, 'codex_preflight', None)
        login_checked = preflight is not None and preflight[0] == container
        login_options = {'refresh_login_on_start': not login_checked} if cfg.engine == 'codex' else {}
        return runtime(cfg.engine).runner(cfg, run_dir, session, metrics, container, study,
            game_server=server, token=token, session_id=session_id,
            resume=resumed_session is not None, resume_note=note,
            **restore_task_flags(cfg, previous, getattr(args, 'initial_goal', None)),
            **login_options,
            playback=playback, start_paused=args.start_paused)

    try:
        if args.prepared or previous:
            from .control import RunControl, control_database
            source = Path(args.prepared) if args.prepared else previous['dir']
            if control_database(source).is_file():
                source_control = RunControl(source)
                preference = source_control.fast_preference()
                if preference is not None:
                    RunControl(run_dir).set_fast(preference)
                RunControl(run_dir).set_effort(source_control.effort_preference())
            RunControl(run_dir).set_cutscene_mode(cfg.cutscene_mode)
            from .action_policy import permissions_for
            RunControl(run_dir).set_action_permissions(permissions_for(cfg).snapshot())
            RunControl(run_dir).set_detour(bool(getattr(cfg, 'allow_detour', False)))
        server = None
        if open_game is not None:
            resumed_session, session_id = choose_session(previous, args.fresh_session, prepared)
            if resumed_session is None:
                session_id = None  # The app-server assigns the ID.
            cfg._user_note = getattr(args, 'note_text', None)
            runner = make_runner(None, None)
            runner.require_exclusive = True
            runner.rpc.exclusive_player = True
            try:
                await runner.claim_thread()
                runner.check_thread_owner()
            except (RuntimeError, OSError, ValueError) as error:
                raise PlayerOwnershipError(f'无法独占 Codex 试玩会话。未启动模型轮次、扣减预算或操作游戏。{error}') from error
            session_id = runner.session_id
            cfg._startup_owner_check = runner.check_thread_owner
            session.prepare_workspace()
            recorder = await asyncio.to_thread(open_game)
            session.map_task = getattr(cfg, '_map_task_runtime', None)
            saved_recording = getattr(cfg, '_recording_resume_manifest', None)
        if cfg.play_scope in ('visited', 'map_task'):
            # The save-bound authorization is committed by connect before any input.
            # Publish its run-state owner first; session identity is finalized below.
            write_run_state(run_dir, cfg, None, previous)
        if open_game is None:
            obs = session.connect()
        else:
            runner.check_thread_owner()
            obs = await asyncio.to_thread(session.connect)
            runner.check_thread_owner()
        initial_goal = getattr(args, 'initial_goal', None)
        if initial_goal is not None:
            session.set_goal(initial_goal, wait_for_entry=True)
        elif getattr(cfg, '_parked_source', None):
            from .parked_run import parked_summary
            session.goals.resume_from_park(parked_summary(cfg._parked_source)['parked_frame'])
        print(f"[run] 已接管游戏：{(obs.get('level') or {}).get('sid',obs.get('scene'))} 房间 {(obs.get('level') or {}).get('room','—')}，存档 {cfg.save}", flush=True)
        if previous:
            session.decision_index = int(previous["metrics"].get("decisions") or 0)
            print(f"[run] 续跑 {previous['dir']}：已通关 {len(metrics.state.splits or [])} 章，现实用时已用 "
                  f"{metrics.elapsed() / 60:.0f} 分钟" + (f"，剩余章节 {cfg.chapters}" if cfg.chapters else ""), flush=True)
        backup_save(obs, run_dir)
        if open_game is None:
            resumed_session, session_id = choose_session(previous, args.fresh_session, prepared)
            if cfg.engine == 'codex' and resumed_session is None:
                session_id = None
        if args.no_agent or cfg.external_player:
            metrics.update(telemetry_source="external", chat_thread_id=cfg.external_player)
        write_run_state(run_dir, cfg, None if args.no_agent or cfg.external_player else session_id, previous,
                        piece_pending=getattr(session, 'chapter_finished', None))
        if args.prepared:
            try:
                prepared_state = load_json(Path(args.prepared) / 'run_state.json')
            except (OSError, ValueError):
                prepared_state = {}
            if prepared_state.get('session_name'):
                state = load_json(run_dir / 'run_state.json')
                state['session_name'] = prepared_state['session_name']
                write_json(run_dir / 'run_state.json', state)
        if recorder is not None:
            recorder.call = session.bridge_call  # 开局时已经开始录制（见 enter_save），之后改用主控的连接
            if getattr(cfg, '_recording_resume_manifest', None):
                cfg._recording_adopted = True
                cfg._keep_frozen = False
        elif args.record and not deferred_recording and not saved_recording:
            recorder = create_recorder()
            from .chapter_recording import wrap
            recorder = wrap(cfg,recorder)
            recorder.start()
        from .chapter_recording import wrap
        recorder = wrap(cfg,recorder)
        if recorder is not None:
            if getattr(cfg,'recording_mode','continuous') == 'chapter':
                session.client.before_step = lambda: session.before_advance(boundary_only=True)
            session.before_advance = recording_guard(recorder, run_dir)
            if deferred_recording:
                session.mark_speedrun_recording()

        capabilities = workspace_capabilities(cfg)
        from .sim_mode import controller_sim
        if controller_sim(cfg):        # 限额：主控私有预测的硬预算（两个执行器相同）
            from .planning_budget import PlanningBudget
            session.planning_budget = PlanningBudget(
                metrics, run_dir / 'planning_budget.json',
                state_path=cfg.workspace_dir / 'game/rounds.json',
                rounds_per_room=cfg.rounds_per_room, death_bonus=cfg.death_bonus, room_scale=cfg.room_scale,
                previous_path=previous['dir'] / 'planning_budget.json' if previous else None,
                legacy=previous is not None)
        playback = Playback(cfg, session, metrics, log=lambda m: print(m, flush=True))
        if playback.collect:
            session.playback = playback
        live = None
        # narrate 与工具状态在所有模式都开（HUD 据 live 把思考放在主位）；直播模式另记 live_mode
        metrics.update(live=True, live_mode=bool(cfg.live), play_mode=describe_mode(cfg), hud_mod=bool(cfg.hud_mod),
                       formal_only=bool(cfg.formal_thought),
                       sim_stats=not (cfg.mode == "explore" and not cfg.sim_assist))
        print(f"[run] 模式：{describe_mode(cfg)}", flush=True)
        if (overrides := prompt_override_hashes()):
            where = "local/prompts" if cfg.profile == "local" else f"配置 {cfg.profile}"
            print(f"[run] 提示词有本机修改（{where}）：{'、'.join(overrides)}", flush=True)
        if session.workspace is not None:
            live = LiveStatus(session.workspace / "game" / "hud_status.json", metrics)
            live.start()
        session.allow_goal_report = not args.no_agent
        if cfg.engine == 'claude' and execution_environment(cfg).local_files:
            from secrets import token_urlsafe
            cfg._host_retry_token = token_urlsafe(32)
        if server is None:
            server = build_server(session, study)
        if open_game is not None:
            runner.game_server = server
        if cfg.external_player:
            from .external_player import ExternalPlayer
            runner = ExternalPlayer(cfg, run_dir, session, metrics, start_paused=args.start_paused)
        if open_game is not None:
            if runner._native_web_task is None or runner._native_web_task.done():
                raise RuntimeError('Codex 私有工具门禁未就绪。')
            web_task = runner._native_web_task
        else:
            app = server.streamable_http_app(streamable_http_path="/mcp", session_idle_timeout=None, host="127.0.0.1",
                                             transport_security=TRANSPORT_SECURITY)
            add_gate_route(app, metrics, cfg.live_remind_s if capabilities.workspace_write else None,
                           session=session)
            context = http_service(app, port=cfg.mcp_port, label='游戏工具服务')
            service = await context.__aenter__()
            http_context = context
            cfg.mcp_port = service.port
            web_task = service.task
        # Preserve the session identity and delivery metadata already written before startup.
        state_path = run_dir / 'run_state.json'
        if state_path.exists():
            state = load_json(state_path)
            state['mcp_port'] = cfg.mcp_port
            write_json(state_path, state)
        if open_game is not None:
            print('[run] 游戏工具仅通过 Codex 私有连接开放', flush=True)
        else:
            print(f"[run] 游戏工具服务：http://127.0.0.1:{cfg.mcp_port}/mcp", flush=True)

        # 等工具服务就绪才认领原录制；之前任何初始化失败均保留原运行供续跑。
        if recorder is None and args.record and saved_recording:
            recorder = Recorder.adopt(session.bridge_call, saved_recording, run_dir,
                                      log=lambda m: print(m, flush=True))
            recorder = wrap(cfg,recorder)
            if getattr(cfg,'recording_mode','continuous') == 'chapter':
                session.client.before_step = lambda: session.before_advance(boundary_only=True)
            cfg._recording_adopted = True
            cfg._keep_frozen = False
            session.before_advance = recording_guard(recorder, run_dir)
            if deferred_recording:
                session.mark_speedrun_recording()
        if open_game is not None:
            runner.check_thread_owner()
            from .lines import publish_latest
            publish_latest(run_dir, cfg.bridge_port, root=REPO_ROOT)
        if getattr(session, 'done', False):
            reason = session.done_reason
        elif cfg.external_player:
            print(f'[run] 已绑定桌面 Player {cfg.external_player}，现实预算 {cfg.max_minutes:g} 分钟', flush=True)
            reason = await runner.run(web_task)
        elif args.no_agent:
            print("[run] --no-agent：工具服务已就绪，按 Ctrl+C 结束", flush=True)
            await web_task
            reason = "手动结束"
        elif session.goals.stop_motion.is_set() or (initial_goal is not None and session.goals.check(session.goal_values())):
            session.finish_user_stop()
            reason = session.done_reason
        else:
            preflight = getattr(args, 'codex_preflight', None)
            valid_preflight = preflight and preflight[1] == cfg.mcp_port
            container = preflight[0] if valid_preflight else None
            if not valid_preflight:
                environment = execution_environment(cfg)
                container = await asyncio.to_thread(environment.prepare, cfg,
                                                    provision=ensure_container)
            if container is not None:
                print(f"[run] 智能体容器：{container}（工作区 {cfg.workspace_dir}）", flush=True)
                session.container = container
            if getattr(cfg, 'sim_relay', False):
                from .sim_relay import SimRelay
                relay = session.sim_relay = SimRelay(session)
                await asyncio.to_thread(relay.start)
            publish_user_note(run_dir, getattr(args, "note_text", None))
            cfg._user_note = getattr(args, "note_text", None)   # 每次上下文压缩后重发原文（note_reminders）
            if runner is None:
                runner = make_runner(container, server, playback=playback if playback.collect else None)
            else:
                runner.check_thread_owner()
                cfg._startup_owner_check = None
                session.client.startup_owner_check = None
                runner.playback = playback if playback.collect else None
                if not runner.paused:
                    metrics.resume(quota=False)
            print(f"[run] 启动智能体：model={cfg.model} effort={cfg.effort} 运行方式 {cfg.runtime} "
                  f"预算 {cfg.max_minutes:g} 分钟", flush=True)
            runner_started = True
            reason = await runner.run()
    except PlayerOwnershipError as error:
        reason = str(error)
        cfg._ownership_refused = True
        print(f'[run] {reason}', flush=True)
        if runner.control:
            runner.control.heartbeat(stopped=True, ownership_error=reason)
        latest = _latest_pointer()
        write_json(REPO_ROOT / 'runs' / 'ownership_refusal.json',
                   {'run': str(run_dir), 'reason': reason, 'active_run': latest})
        from .telemetry import publish
        publish(run_dir, 'system:player-ownership', reason, role='system', kind='系统')
    except BaseException as error:
        primary = error
        if isinstance(error, Exception):
            print(f'[run] 主控启动或运行异常，开始收尾：{type(error).__name__}: {error}', flush=True)
        raise
    finally:
        # Commit the ownership decision before cleanup that may itself fail.
        # The outer socket/error cleanup must never undo a reached goal's hold.
        cleanup_errors = []
        if open_game is not None and runner is not None and not runner_started:
            try:
                await runner.release_unstarted_thread()
            except BaseException as error:
                cleanup_errors.append(('Codex 会话', error))
        parked = bool(runner and getattr(runner, 'parked_for_switch', False))
        try:
            if (primary is not None and open_game is not None and getattr(cfg, '_startup_owner_check', None)
                    and previous and _previous_kept_frozen(previous)):
                shutdown = 'retain'
            elif getattr(session, 'speedrun_recording_uncertain', False):
                shutdown = 'retain'
            elif saved_recording and not getattr(cfg, '_recording_adopted', False):
                # Startup/adopt failure must not release another run's live capture.
                shutdown = 'retain'
            elif parked:
                shutdown = 'release' if primary is None else 'retain'
            else:
                shutdown = _shutdown_mode(cfg, args, session,
                                          interrupted=bool(runner and (runner.interrupted_for_resume
                                                               or getattr(runner, 'retain_for_resume', False))),
                                          model_failed=bool(runner and getattr(runner, 'retain_on_model_failure', False)
                                                            and not runner.stop_requested))
        except BaseException as error:
            # An unconfirmed ownership decision cannot authorize release.
            shutdown = 'retain'
            cleanup_errors.append(('归还判定', error))
        cfg._keep_frozen = shutdown != 'release'
        finish_error = None
        if session.done and session.done_reason in ("章节完成", "分段完成"):
            try:
                await asyncio.to_thread(session.finish_at_results if session.done_reason == "章节完成"
                                        else session.finish_at_checkpoint)
            except BaseException as error:
                finish_error = str(error)
                print(f"[run] 结算收尾未完成：{error}", flush=True)
                if not isinstance(error, Exception):
                    cleanup_errors.append(('结算收尾', error))
        try:
            metrics.update(status="done" if session.done else "stopped")
        except BaseException as error:
            cleanup_errors.append(('运行状态', error))
        # HTTP must stop before capture release or potentially slow movie work.
        if http_context is not None:
            try:
                await http_context.__aexit__(type(primary) if primary else None, primary,
                                             primary.__traceback__ if primary else None)
            except BaseException as error:
                cleanup_errors.append(('HTTP 服务', error))
        if relay := getattr(session, 'sim_relay', None):
            try:
                await asyncio.to_thread(relay.close)
            except BaseException as error:
                cleanup_errors.append(('主控速通模拟', error))
        if playback is not None:
            try:
                playback.close()
            except BaseException as error:
                cleanup_errors.append(('规划回放', error))
        if live is not None:
            try:
                live.close()
            except BaseException as error:
                cleanup_errors.append(('工作区进度', error))
        recording = None
        recording_error = None
        recording_stopped = not recorder
        if recorder:
            try:
                def release_after_capture():
                    session.bridge_call('deactivate')
                    cfg._game_released=True
                    print('[run] 锁步录制已停止，已交还游戏控制；视频后处理继续进行',flush=True)
                if shutdown == 'retain':
                    try:
                        recording = recorder.retain()
                        cfg._recording_retained = True
                    except Exception as exc:
                        print(f'[record] 保留录制失败，改为收尾本段：{exc}', flush=True)
                        recording = recorder.stop(defer_postprocessing=bool(runner and runner.interrupted_for_resume))
                elif shutdown == 'freeze':
                    recording = recorder.stop()
                else:
                    recording = recorder.stop() if parked else recorder.stop(on_capture_stopped=release_after_capture)
                    recording_stopped = not recorder.started
            except BaseException as error:  # Recording failures still preserve the remaining cleanup.
                recording_error = str(error)
                print(f"[record] 停止录制失败：{error}", flush=True)
                if not isinstance(error, Exception):
                    cleanup_errors.append(('录制收尾', error))
        if parked and (primary is not None or cleanup_errors or not recording_stopped):
            cfg._keep_frozen = True
            if recorder:
                cfg._recording_retained = True
        # 锁步结束后先释放，外层finally仍负责关闭连接及异常兜底；暂停不走结束流程。
        summary = None
        try:
            summary = metrics.snapshot()
            if task := getattr(cfg, '_map_task_runtime', None):
                summary['map_task'] = task.status()
            goal = session.goals.snapshot()
            summary.update(stop_reason=goal["stop_reason"] if goal.get("completion_report") else reason,
                           completed=session.done and session.done_reason in ("章节完成", "分段完成", "地图目标达成"),
                           custom_goal_reached=bool(goal.get('reached') and not session.goals.immediate),
                           user_stopped=session.user_stopped, agent_stop=getattr(session, "agent_stop", None), goal=goal,
                           chapters=cfg.chapters, splits=metrics.state.splits or [],
                           plan=[p.row() for p in cfg.plan] if cfg.plan else None,
                           total_time_ticks=total_time_ticks(metrics.state, session),
                           start_sid=session.start_sid, end_scene=session.end_scene, finish_error=finish_error, turns=runner.turns if runner else 0,
                           game_process_id=getattr(session, 'game_process_id', None),
                           session_id=runner.session_id if runner else None, run_dir=str(run_dir),
                           resumed_from=str(previous["dir"]) if previous else None,
                           kb_study=study.summary() if study else None, recording=recording,
                           retained_for_resume=shutdown == 'retain' or parked)
            if recording_error is not None:
                summary['recording_error'] = recording_error
                summary['recording_pending'] = True
            if cfg.external_player:
                summary['external_player'] = cfg.external_player
            if getattr(cfg, '_ownership_refused', False):
                summary['ownership_error'] = reason
            if cleanup_errors:
                summary['cleanup_errors'] = [f'{label}：{error}' for label, error in cleanup_errors]
            game_watch = getattr(session, 'game_watch', None)
            if game_watch is not None:
                game_watch.close()      # Looks once more, so a game that has just exited is on record.
            if game_exits := list(getattr(game_watch, 'records', None) or []):
                summary['game_exits'] = game_exits      # Also in game_exits.jsonl the moment the game exits.
            if run_log.is_crash(primary):
                # Without this the summary only says "中断"; the traceback goes to controller_error.txt.
                summary['error'] = run_log.describe(primary)
                if not goal.get("completion_report"):
                    summary['stop_reason'] = run_log.crash_reason(primary)
            from .game_watch import exit_stop_reason
            # Only when the run broke off (an exception or an interrupt). A reason the runner returned itself
            # (the user's stop, the time budget) stays; game_exits above still shows the exit.
            if gone := exit_stop_reason(game_watch, finished=bool(primary is None or session.done
                                                                   or goal.get("completion_report"))):
                # The cause, not its consequence: the connection failure stays in summary['error'].
                summary.update(stop_reason=gone, stop_cause='game_exit')
            if parked and primary is None and not cleanup_errors and recording_stopped:
                summary.update(parked=True, parked_slot=cfg.save_slot, parked_save=cfg.save,
                               parked_frame=runner.parked_frame)
            (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        except BaseException as error:
            cleanup_errors.append(('总结生成与写入', error))
        if cleanup_errors:
            for label, error in cleanup_errors:
                print(f'[run] {label}清理失败：{error}', flush=True)
                if primary is not None:
                    primary.add_note(f'{label}清理失败：{error}')
            if primary is None:
                raise cleanup_errors[0][1]
    return summary


def total_time_ticks(state, session) -> int:
    """总结里的总计时：已完成各截之和，加上没完成的这一截在计划章节里已经用掉的计时（各段会话之和）。
    这一截已完成时不再加；停在计划外地图时不加它的章节计时，只加计划章节此前各段会话（含离开前最后那段）。
    没有绕行时与原来相同。"""
    if (getattr(session, 'speedrun_target_ticks', None) is not None or state.piece_done
            or session.chapter_finished or session.done_reason in ("章节完成", "分段完成")):
        return state.completed_ticks
    if getattr(session, '_requires_single_run', lambda: False)() and getattr(state, 'chapter_time_valid', None) is False:
        return state.completed_ticks
    banked = int(getattr(state, 'plan_banked_ticks', 0) or 0)
    if getattr(session, 'off_plan', lambda: False)():
        return state.completed_ticks + banked + int(getattr(state, 'plan_session_ticks', 0) or 0)
    return state.completed_ticks + banked + state.chapter_time_ticks


def choose_session(previous: dict | None, fresh: bool, prepared: dict | None = None) -> tuple[str | None, str]:
    """(接续的会话编号或 None, 这次用的会话编号)。接班会话的目录（session_pending，见 chat.successor_run）里
    新会话还没开始过：用它记下的编号新开一个会话；--fresh-session 总是另起新编号。"""
    if prepared:
        return prepared["session_id"], prepared["session_id"]
    state = previous["state"] if previous else {}
    if previous and not fresh and state.get("session_id"):
        if state.get("session_pending"):
            return None, state["session_id"]
        return state["session_id"], state["session_id"]
    return None, str(uuid.uuid4())


def recording_guard(recorder: Recorder, run_dir: Path):
    """Before input, recover failed capture into the same logical recording or pause."""
    warned = []

    def warn_no_picture():
        """OBS 一直接不到游戏画面不算录像失败（帧和声音照录），但成片是黑的：提醒一次。"""
        text = ('OBS 一直没有接到游戏画面：帧和声音照常录，画面是黑的。请看 OBS 场景里“游戏采集”选的是不是这个游戏窗口、'
                '窗口有没有最小化；接上以后的画面会正常录进去。')
        warned.append(text)
        print('[record] ' + text, flush=True)
        try:
            from .telemetry import publish
            publish(run_dir, 'system:recording-no-picture', text, role='system', kind='系统')
        except Exception as exc:  # noqa: BLE001
            print(f'[record] 发布没有画面的提醒失败：{exc}', flush=True)

    def check(boundary_only=False):
        reason = '录制安全检查未通过'
        try:
            from .chapter_recording import ChapterRecording
            if isinstance(recorder,ChapterRecording):
                recorder.before_step()
            if boundary_only:
                return
            recorder.check_window()
            try:
                reason = recorder.segment_failed()
                if not reason:
                    if getattr(recorder, 'no_picture', False) is True and not warned:
                        warn_no_picture()
                    return
                recorder.roll(reason)
            except RecordingError:
                raise
            except Exception as exc:  # noqa: BLE001
                # A failed hello/file read is also an unverified capture, not
                # permission to advance without recording. Ordinary window
                # errors keep the generic callback behavior outside this block.
                raise RecordingHalt(f'无法确认录制安全状态：{exc}') from exc
        except RecordingError as exc:
            # GameSession intentionally ignores ordinary window-check errors.
            # Recording ownership/ledger failures must cross that boundary as
            # RecordingHalt, including failures before roll is reached.
            halt = exc if isinstance(exc, RecordingHalt) else RecordingHalt(f'录制安全检查失败：{exc}')
            from .control import RunControl
            try:
                RunControl(run_dir).enqueue('pause', json.dumps({'pause_fault': {
                    'category': 'recording', 'reason': str(exc)}}, ensure_ascii=False))
            except Exception as again:  # noqa: BLE001
                print(f'[record] 暂停试玩失败：{again}', flush=True)
            print(f'[record] {exc}：试玩已暂停', flush=True)
            try:
                from .telemetry import publish
                publish(run_dir, f'system:recording-halt:{int(time.time())}',
                        f'录像中断（{reason}），录制检查或恢复失败：{exc}。试玩已暂停，游戏保持冻结；'
                        '处理好 OBS 或录制记录后重试，以原会话恢复；仅明确放弃旧录像时使用 --new-recording。', role='system', kind='系统')
            except Exception as again:  # noqa: BLE001
                print(f'[record] 发布暂停通知失败：{again}', flush=True)
            if halt is exc:
                raise
            raise halt from exc
        from .telemetry import publish
        publish(run_dir, f'system:recording-roll:{len(recorder.segments)}',
                f'录像捕获中断（{reason}）：原内容已保留，已恢复同一录制会话（{recorder.opts.dir.name}）。'
                '故障中未录下的帧不会补造，恢复边界写入录制记录。', role='system', kind='系统')
    return check


def publish_user_note(run_dir: Path, text: str | None) -> None:
    """--note-file 的留言附在开场消息里发给智能体；同时记进公开事件，控制台的对话栏里能看到发了什么。"""
    if text:
        from .telemetry import publish
        publish(run_dir, "user:note-file", text, role="user", kind="用户 · 局间留言（附在开场消息里）")


def restore_task_flags(cfg, previous, initial_goal=None) -> dict:
    """恢复试玩时规则里是否带任务目标、开场是否重述已登记目标。省略只用于 Codex（运行说明、配置 targets、
    指南补读与已登记目标都从会话和工作区记录恢复）；Claude 续跑照旧带上。地图任务的完整顺序通过指南交付，
    正式续跑仍提供这一节。首次开局和用户新登记的目标两者都带。"""
    codex = getattr(cfg, 'engine', 'claude') == 'codex'
    return {'include_task': previous is None or not codex or getattr(cfg, 'map_task', None) is not None,
            'announce_goal': previous is None or initial_goal is not None or not codex}


def opening_note(cfg, previous, resumed_session, user_note: str | None = None, *, include_rules=True) -> str | None:
    """续跑时代替开局的第一条消息：追加了新章节（原计划已全部通关）时说开始新的一章，否则说中途被打断后接着玩。
    user_note（--note-file）放在主控说明之后；仅 Claude 续跑另附快照兼容规则。"""
    if not previous:
        return None
    extra = f"\n\n（用户留言）\n{user_note}" if user_note else ""
    if getattr(cfg, '_parked_source', None):
        note = ('（系统）已切回这个工作区和原会话，游戏按原生存档载入。请先 observe 核对位置，'
                '房间内部状态可能已重建。若在选章菜单，由你选择本次任务允许的地图。') + extra
        return note + current_rules_note(cfg) if include_rules else note
    if getattr(cfg, "_extended_plan", None):
        note = next_chapter_prompt(cfg, fresh_session=not resumed_session) + extra
        return note + current_rules_note(cfg) if resumed_session and include_rules else note
    gap = max(0.0, time.time() - float(previous["metrics"].get("written_wall") or time.time())) / 60
    if resumed_session:
        return resume_prompt("主控中断后续跑", gap) + extra + (current_rules_note(cfg) if include_rules else '')
    frozen = _previous_kept_frozen(previous)
    history = ("之前的对话不在了，但工作区里的笔记、程序与 game/ 文件都在。先查阅 /workspace/notes.md。"
               if workspace_capabilities(cfg).workspace_read else "之前的对话不在了；当前没有工作区文件工具，以最新观测为准。")
    state = ("游戏一直冻结在中断时的那一帧，章节计时没有走。" if frozen else
             "上次退出后已交还游戏控制，游戏状态可能发生变化。")
    return "（系统）主控中断后续跑，这是一个新的会话：" + history + state + "调用 observe 核对当前状态后继续游玩。" + extra


def abandon_recording(bridge_port: int, saved: dict | None, previous_dir, problem, *, owner_check=None) -> dict:
    """--new-recording：原录像接不上时放弃它，这次续跑另起一段录像；返回最新的 hello。
    OBS 还开着同一目录的录像（例如独立音频停了）就先收尾它；OBS 已经停了就把会话标成 abandoned；
    OBS 正在录别的会话时不动它，照常报错（不能另开录像）。"""
    from tools.bridge_client import BridgeClient  # noqa: WPS433
    client = BridgeClient(port=bridge_port, timeout=900)
    client.startup_owner_check = owner_check
    try:
        hello = client.call('hello')
        if pending_recording(saved):
            clock = hello.get('clock') or {}
            plugin = clock.get('plugin') or {}
            state = plugin.get('state')
            recording = state == 'recording' or plugin.get('recording') is True
            same = bool(plugin.get('dir')) and Path(plugin['dir']).resolve() == Recorder.capture_directory(saved)
            # OBS 断开后桥接仍报告断开前的插件状态：还在"录制/收尾中"的收不了尾，只能放弃；
            # 已经编码完（finished/failed）的同目录录像照常收尾，生成成片与纯享版，不标成放弃
            connected = clock.get('connected') is not False
            if same and ((connected and (recording or state == 'finishing')) or state in {'finished', 'failed'}):
                print(f"[record] 原录像接不上（{problem}）：先收尾它", flush=True)
                Recorder.finish_saved(client.call, saved, previous_dir, log=lambda m: print(m, flush=True))
            else:
                Recorder.abandon_saved(saved, problem)
                try:
                    # Chapters closed before the failure keep their footage; publish
                    # their derivatives offline before the new recording starts.
                    Recorder.finish_closed_offline(saved, log=lambda m: print(m, flush=True))
                except Exception as exc:  # noqa: BLE001（离线收尾失败不阻止另起录像，章节保持待收尾）
                    print(f'[record] 已关闭章节的离线收尾未完成，保持待收尾：{exc}', flush=True)
            hello = client.call('hello')
        Recorder.validate_resume(None, hello)          # OBS 还在录别的会话：不另开录像
        print(f"[record] 已放弃原录像（{problem}）：这次续跑另起一段录像", flush=True)
        return hello
    finally:
        client.close()


def resume_recording_mode(cfg, args, saved, hello) -> str:
    """续跑时这次的录制方式：'live' 接续仍在录的原编码器，'recover' 恢复到原录制会话，'new' 在新运行目录另起录像（或不录）。

    追加章节（--chapters / --segments）且原录像已正常收尾（finished）时另起新录像：上一章的录像目录与成片原样保留，
    不把下一章拼进去。只有明确 --new-recording 才放弃尚未收尾的原录像。"""
    state = (saved or {}).get('state')
    previous_state = (getattr(args, 'previous', None) or {}).get('state', {})
    if (saved and getattr(cfg, 'speedrun_record_on_demand', False)
            and previous_state.get('speedrun_record_on_demand') is not True):
        if state not in {'finished', 'failed', 'abandoned'} or pending_recording(saved):
            raise RecordingError('旧录像需要先收尾，才能进入由 Player 开录的限时速通')
        Recorder.validate_resume(None, hello)
        return 'new'
    if getattr(args, 'new_recording', False):
        return 'live' if Recorder.validate_resume(saved, hello) else 'new'
    if saved and not args.record and state in {'finished', 'failed', 'abandoned'}:
        print(f"[record] 原录像已结束（{state}）：这次 --no-record 续跑不录制，原录像文件保持不变", flush=True)
        return 'new'
    if saved and state == 'finished' and getattr(cfg, '_extended_plan', None):
        print(f"[record] 上一章的录像已正常收尾（{saved['options']['dir']}）：这次追加章节另起新录像，"
              '原录像目录与成片保持不变', flush=True)
        return 'new'
    if saved and state == 'abandoned':
        reason = saved.get('abandoned_reason')
        raise RecordingError('原录制会话已被放弃' + (f'（{reason}）' if reason else '') + '，不能再恢复：'
                             '这次续跑要录制请加 --new-recording 另起新录像（原录像文件保持不变），不录制请加 --no-record')
    return Recorder.resume_mode(saved, hello)


def main(claim=None) -> int:
    cfg, args = parse_args()
    if claim is not None:
        claim(cfg, args)
    try:
        return _main(cfg, args)
    except BaseException as exc:
        callback = getattr(cfg, '_pause_callback', None)
        if callback is not None and run_log.is_crash(exc):
            callback.notify(run_log.crash_reason(exc), category='controller', error=exc,
                            outcome='failed', agent=cfg.agent)
        raise
    finally:
        if callback := getattr(cfg, '_pause_callback', None):
            callback.close()


def prepare_game_start(cfg, args, previous):
    from .bridge_requirements import preflight_bridge, require_summit_epilogue
    owner_check = getattr(cfg, '_startup_owner_check', None)
    if owner_check:
        owner_check()
    hello = preflight_bridge(cfg.bridge_port)
    external_player = getattr(cfg, 'external_player', None)
    if external_player and not previous and any(hello.get(key) for key in ('active', 'input_owned', 'record_chapter_active')):
        raise SystemExit('游戏已被接管或仍在录制；请先结束当前运行，或从原桌面运行续跑')
    require_summit_epilogue(cfg, hello)
    from .speedrun_goal import require_capture_bridge
    require_capture_bridge(cfg, hello)
    if getattr(cfg, '_parked_needs_release_check', False) and hello.get('active') is not False:
        raise SystemExit('上次挂起未确认交还游戏，请先在控制台交还游戏控制，再恢复挂起试玩')
    if getattr(cfg, 'play_scope', 'chapter') == 'visited' and hello.get('map_entry_set') is not True:
        raise RuntimeError('自由探索需要桥接 1.10.0 的地图集合门禁；未开始录制或进档')
    if getattr(cfg, 'allow_detour', False) and getattr(cfg, 'play_scope', 'chapter') != 'visited' and hello.get('map_entry_set') is not True:
        raise RuntimeError('计划外地图需要桥接 1.10.0 的地图集合门禁；未开始录制或进档')
    if (args.record and getattr(cfg,'recording_mode','continuous') == 'chapter' or any(getattr(cfg,key,False) for key in
            ('freeze_chapter_select','freeze_file_select','freeze_main_menu'))) and hello.get('chapter_recording') != 1:
        raise SystemExit('按章录制与菜单冻结设置需要桥接 1.9.0；请先更新 Bridge，未启动录制或游戏输入')
    if getattr(cfg, 'map_task', None):
        from tools.bridge_client import BridgeClient
        from .campaign_catalog import read_catalog
        from .map_task import MapTask, read_checkpoint, resume_spec
        if hello.get('map_task') is not True:
            raise RuntimeError('地图任务需要支持持久范围和原生目标事件的 Bridge')
        checkpoint = None
        client = BridgeClient(port=cfg.bridge_port, timeout=30)
        try:
            catalog = read_catalog(client)
            if previous:
                # Read the goal list and its cursor together after acquiring the bridge.
                checkpoint = read_checkpoint(previous['dir'], previous['state'].get('map_task'), required=True)
                cfg.map_task = resume_spec(checkpoint, cfg.map_task if args.map_task is not None else None)
                MapTask(cfg.map_task, catalog, previous['dir'], cfg.save_slot, save_state=False, checkpoint=checkpoint)
        finally:
            client.close()
        cfg._map_task_start = catalog, checkpoint
    saved_recording = None
    try:
        parked_source = getattr(cfg, '_parked_source', None)
        saved_recording = Recorder.saved_session(args.previous['dir']) if args.previous and not parked_source else None
        if parked_source:
            Recorder.validate_resume(None, hello)
        if (args.previous and getattr(cfg,'recording_mode','continuous') != (args.previous.get('state') or {}).get('recording_mode','continuous') and saved_recording):
            clock=hello.get('clock') or {};plugin=clock.get('plugin') or {}
            if saved_recording.get('state') not in {'finished','failed','abandoned'} or clock.get('lockstep') or plugin.get('state') in {'recording','finishing'}:
                raise SystemExit('切换按章／连续录像前，请先停止并完整保存原录像；不会把在录的原片隐式转换')
            if saved_recording.get('chapter_playlist'):
                if pending_recording(saved_recording):
                    raise SystemExit('分章清单仍有待收尾的片段，先完整保存后再切换录制方式')
        if getattr(cfg,'recording_mode','continuous') == 'chapter' and not args.new_recording:
            from .chapter_recording import resolve_saved
            saved_recording = resolve_saved(saved_recording,hello,prepare_next=args.record)
        recording_mode = resume_recording_mode(cfg, args, saved_recording, hello)
        if getattr(cfg, 'speedrun_summit_epilogue', False) and cfg.chapter == 8 and recording_mode == 'new':
            raise SystemExit('续跑尾声需要接回 7A 的原录像，未启动新录像或接管游戏')
        if recording_mode == 'new':
            saved_recording = None
        resume_recording = recording_mode != 'new'
    except RecordingError as exc:
        if not (args.previous and args.new_recording):
            print(f"[record] {exc}", flush=True)
            if args.previous and (saved_recording or {}).get('state') != 'abandoned':
                print("[record] 原录像保持，处理故障后正常 --resume 会重试恢复；仅明确放弃它时加 --new-recording"
                      "（控制台里用“另起录像续跑”）；不续跑时在控制台交还游戏控制", flush=True)
            raise GameStartRejected
        try:
            hello = abandon_recording(cfg.bridge_port, saved_recording, previous['dir'], exc,
                                      **({'owner_check': owner_check} if owner_check else {}))
        except RecordingError as again:
            print(f"[record] {again}", flush=True)
            raise GameStartRejected from again
        saved_recording, resume_recording, recording_mode = None, False, 'new'
    if resume_recording:
        if not args.record:
            if recording_mode == 'live':
                print('[record] 原录像仍在继续，不能用 --no-record 续跑；请先收尾录像（控制台交还游戏控制时会收尾）', flush=True)
            else:
                print(f"[record] 原录像尚未收尾（{saved_recording.get('state')}），不能用 --no-record 续跑：请不加 --no-record 正常 --resume，"
                      '以原会话恢复并收尾；确定放弃原录像时加 --new-recording', flush=True)
            raise GameStartRejected
        cfg._recording_resume_manifest = saved_recording
        cfg._keep_frozen = True  # 新主控完成接管前，启动失败不得破坏原冻结和录制。
        cfg.continuous_music = saved_recording['options']['continuous_music']
    if cfg.hud_mod and not hello.get("mod_hud"):
        print("[run] 桥接还不支持游戏内 HUD（需要 0.13.0）：这次改用网页 HUD", flush=True)
        cfg.hud_mod = False
    return hello, saved_recording, resume_recording, recording_mode


def start_map_task(cfg, run_dir):
    """把开局前核对过的地图目录与续跑进度写进本次运行目录，建好这次的地图任务。"""
    if not getattr(cfg, 'map_task', None):
        return
    from .map_task import MapTask
    catalog, checkpoint = cfg._map_task_start
    write_json(run_dir / 'campaign_catalog.json', catalog, indent=2)
    cfg._map_task_runtime = MapTask(cfg.map_task, catalog, run_dir, cfg.save_slot, checkpoint=checkpoint)


def _latest_pointer():
    try:
        return (REPO_ROOT / 'runs' / 'latest.txt').read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        return None


def _main(cfg, args) -> int:
    if getattr(cfg, 'external_player', None):
        print('[run] 无法独占桌面端持有的 Codex 会话。未启动模型轮次、扣减预算或操作游戏。'
              '请结束试玩轮次并关闭它在桌面端的标签，从原运行目录用 --take-over-player 交给主控。', flush=True)
        return 2
    if cfg.create_save:
        from .saves import validate_selection
        validate_selection(cfg.save, True, cfg.chapter)
    if args.prepared:
        # 在选档、录制或连接游戏前验证，错误的准备目录不能导致游戏动作。
        from .prepared import load_preparation
        from .kb_access import prepare_view
        prepare_view(cfg)
        from .sim_mode import sim_readme
        preparation_study = KbStudy(cfg.kb_dir, cfg.study_minutes, sim_readme(cfg), required=cfg.kb_required)
        load_preparation(args.prepared, cfg, preparation_study)
    previous = args.previous
    from .parked_run import check_reserved_slot
    check_reserved_slot(REPO_ROOT / 'runs', cfg, previous)
    if not port_free(cfg.mcp_port):
        raise SystemExit(f"端口 {cfg.mcp_port} 已被占用：可能有另一个主控在运行，或用 --mcp-port 换一个端口")
    managed_codex = not (args.no_agent or cfg.external_player) and cfg.engine == 'codex'
    exclusive_host = managed_codex and execution_environment(cfg).local_files
    cfg._private_player_control = exclusive_host and sys.platform == 'win32'
    if exclusive_host and (not math.isfinite(cfg.max_minutes) or cfg.max_minutes <= 0
                           or (previous and cfg.budget_seconds <= float(previous['metrics'].get('elapsed_s') or 0))):
        print('[run] 没有可用的现实时间预算。请用 --max-minutes 指定大于已用时间的总上限。', flush=True)
        return 2
    if managed_codex and not exclusive_host:
        from .codex_preflight import verify_model
        log_dir = REPO_ROOT / 'local' / 'codex-preflight' / uuid.uuid4().hex
        try:
            environment = execution_environment(cfg)
            container = environment.prepare(cfg, lambda message: print(message, flush=True), provision=ensure_container)
            print(f'[run] 正在验证 Codex 执行环境 {container or environment.name} 的模型访问', flush=True)
            asyncio.run(verify_model(cfg, container, log_dir))
        except (RuntimeError, OSError) as exc:
            print(f'[run] Codex 开局预检失败，未接管游戏或启动录像。{exc}。预检日志 {log_dir}', flush=True)
            return 2
        args.codex_preflight = (container, cfg.mcp_port)
    external_player = getattr(cfg, 'external_player', None)
    if not exclusive_host:
        try:
            game_setup = prepare_game_start(cfg, args, previous)
        except GameStartRejected:
            return 2
    from .runtimes import runtime
    token = None if args.no_agent or cfg.external_player else runtime(cfg.engine).token(cfg)
    hud_port = None if args.no_hud else args.hud_port
    publication = {}
    deferred = not exclusive_host and bool(getattr(cfg, 'map_task', None))
    run_dir = make_run_dir(cfg.agent, publish=not (exclusive_host or deferred), bridge_port=cfg.bridge_port,
                           hud_port=hud_port, publication=publication)
    run_log.attach(run_dir)   # Timestamped copy of this process's output, including what came before.
    from .pause_callback import owner
    callback = owner(cfg, run_dir, args.previous['dir'] if args.previous else None)
    print(f"[run] 日志目录：{run_dir}", flush=True)
    mod_hud = None
    recorder = None
    obs_launched = False
    handoff_needed = False
    summary = None
    summary_changed = False
    def open_game():
        nonlocal mod_hud, recorder, obs_launched, handoff_needed
        hello, saved_recording, resume_recording, recording_mode = (
            prepare_game_start(cfg, args, previous) if exclusive_host else game_setup)
        if exclusive_host:
            cfg._startup_owner_check()
            start_map_task(cfg, run_dir)
        if getattr(cfg, '_recording_resume_manifest', None):
            Recorder.link_saved(cfg._recording_resume_manifest, run_dir)
        mod_hud = start_mod_hud(cfg, run_dir)
        if args.record and (not getattr(cfg, 'speedrun_record_on_demand', False) or resume_recording):
            obs_launched = ensure_obs()
        if recording_mode == 'recover':
            from tools.bridge_client import BridgeClient
            recovery_client = BridgeClient(port=cfg.bridge_port, timeout=120)
            recovery_client.startup_owner_check = getattr(cfg, '_startup_owner_check', None)
            try:
                Recorder.validate_recovery(saved_recording, recovery_client.call('hello'))
                recovery_client.call('activate', entities=False, tiles=False, continuous_music=cfg.continuous_music)
                recovered = Recorder.recover(recovery_client.call, saved_recording, run_dir,
                                             log=lambda m: print(m, flush=True))
                # Chapter mode: the playlist owner must wrap the recovered chunk
                # before enter_save or the session can advance the game. A
                # rejected wrap keeps the live chunk for the next resume.
                from .chapter_recording import wrap
                recorder = wrap(cfg, recovered)
                handoff_needed = True
            except BaseException:
                # An asynchronous start may have succeeded despite a lost ACK.
                # Keep this owner and OBS available for the next recovery try.
                cfg._keep_frozen = True
                cfg._recording_retained = True
                raise
            finally:
                recovery_client.close()
        if previous and check_resume_position(cfg):
            handoff_needed = True
        elif previous or not cfg.skip_enter:
            # 新开一局，或续跑时游戏不在要续跑的关卡里（两章之间中断、游戏重启过）：用菜单宏进入
            if (args.record and not getattr(cfg, 'speedrun_record_on_demand', False)
                    and not getattr(cfg, '_recording_resume_manifest', None)):
                # 开局（选存档、进章节）也录进录像：录制从选档页开始。HUD 服务先起来，显示这一局的名字
                if not (args.no_hud or exclusive_host):
                    from overlay.server import start_in_thread  # noqa: WPS433
                    start_in_thread(args.hud_port)
                    write_placeholder_metrics(run_dir, cfg)
                recorder = Recorder(None, options_from(run_dir, args.ffmpeg, args.record_video_args,
                                                       args.audio_offset_ms, args.record_marker,
                                                       continuous_music=cfg.continuous_music),
                                    log=lambda m: print(m, flush=True))
                recorder.bind_run(run_dir)
                from .chapter_recording import wrap
                recorder = wrap(cfg,recorder)
            enter_save(cfg, recorder, player=not args.no_agent or bool(external_player))
            handoff_needed = True
        return recorder

    try:
        if deferred:
            # Keep the previous frozen run reachable until validation and both files succeed.
            from .lines import publish_latest
            start_map_task(cfg, run_dir)
            publication = publish_latest(run_dir, cfg.bridge_port, root=REPO_ROOT)
        if exclusive_host:
            summary = asyncio.run(run_async(cfg, args, run_dir, token, previous, open_game=open_game))
        else:
            summary = asyncio.run(run_async(cfg, args, run_dir, token, previous, open_game()))
    except GameStartRejected:
        return 2
    except KeyboardInterrupt:
        print("[run] 已中断", flush=True)
        return 130
    except RecordingError as exc:
        print(f"[record] {exc}", flush=True)
        callback.notify(str(exc), category='recording', error=exc, outcome='failed', agent=cfg.agent,
                        session_id=(args.previous or {}).get('state', {}).get('session_id'))
        return 2
    except BaseException as exc:
        if run_log.record_crash(run_dir, exc):
            print(f"[run] 主控因异常退出，完整异常链见 {run_dir / run_log.ERROR_NAME}", flush=True)
        raise
    finally:
        try:
            keep_frozen = bool(getattr(cfg, '_keep_frozen', False))
            parked_release_pending = getattr(cfg, '_parked_release_pending', False)
            if ((recorder is not None and recorder.started) or parked_release_pending
                    or (handoff_needed and not getattr(cfg, '_game_released', False) and not keep_frozen)):
                # 进入存档后、正式会话创建前也可能失败；此时原宏连接已经关闭，在这里收尾并恢复游戏。
                from tools.bridge_client import BridgeClient  # noqa: WPS433
                client = BridgeClient(port=cfg.bridge_port, timeout=120)
                try:
                    if recorder is not None and recorder.started:
                        recorder.call = client.call
                        try:
                            # 已经停过一次（运行里收尾失败或超时）时只短等一下；失败只记下，不让收尾报堆栈退出
                            result = recorder.stop(timeout=60.0 if recorder._stop.requested else 900.0)
                            if summary is not None and result is not None:
                                summary['recording'] = result
                                summary.pop('recording_error', None)
                                summary.pop('recording_pending', None)
                                summary_changed = True
                        except Exception as exc:  # noqa: BLE001
                            if summary is not None:
                                summary['recording_error'] = str(exc)
                                summary['recording_pending'] = True
                                summary_changed = True
                            print(f"[record] 收尾时停止录制失败：{exc}", flush=True)
                finally:
                    try:
                        if not keep_frozen:
                            client.call('deactivate')
                            if parked_release_pending:
                                from .parked_run import note_release
                                note_release(run_dir, released=True)
                    finally:
                        client.close()
        finally:
            if recorder is not None and getattr(cfg,'recording_mode','continuous') == 'chapter' and recorder._recovery_start is not None:
                cfg._recording_retained = True
            if publication and getattr(cfg, '_recording_resume_manifest', None) and not getattr(cfg, '_recording_adopted', False):
                from .lines import restore_latest
                try:
                    restore_latest(run_dir, previous['dir'], cfg.bridge_port, root=REPO_ROOT, publication=publication)
                except OSError as error:
                    print(f'[run] 恢复录像交接前的运行指针失败：{error}', flush=True)
            if mod_hud is not None:
                mod_hud.close()
            obs_launched = obs_launched or getattr(cfg, '_speedrun_obs_launched', False)
            if obs_launched and not args.keep_obs_open and not getattr(cfg, '_recording_retained', False):
                close_obs()
            elif obs_launched:
                print("[record] 保留 OBS：录像等待续跑，或已启用 --keep-obs-open；最终收尾前不要关闭 OBS", flush=True)
    if (callback.finish_command and not summary.get('retained_for_resume')
            and not getattr(cfg, '_recording_retained', False)
            and not getattr(cfg, '_ownership_refused', False)):   # 没抢到会话：从没接管过游戏，不算试玩结束
        try:
            if summary_changed:
                write_json(run_dir / 'summary.json', summary)
        except OSError as exc:
            run_log.log_exception('[callback] 结束摘要写入失败，未发结束通知', exc)
        else:
            callback.notify_finished(summary)
    print(f"[run] 结束：{summary['stop_reason']}；决策 {summary['decisions']} 次，死亡 {summary['deaths']} 次，"
          f"用时 {summary['elapsed_s']:.0f} 秒（思考 {summary['thinking_s']:.0f}，工具 {summary['tool_s']:.0f}，"
          f"游戏推进 {summary['play_game_s'] + summary['auto_game_s']:.0f}）"
          + (f"；准备阶段 {summary['study_s']:.0f} 秒，知识库已读 {summary['kb_study']['progress']:.0%}"
             if summary.get("kb_study") else ""), flush=True)
    return 0 if summary["completed"] or summary.get("user_stopped") or summary.get("parked") or (summary.get("goal") or {}).get("completion_report") else 1


def claim_controller_lease():
    """命令行启动时持有主控互斥锁（后台宿主已代为持有时跳过），供维护与重启工具核验归属。"""
    from .game_process import hold_cli_controller_lease
    from .lines import controller_ports
    try:
        bridge_port, mcp_port = controller_ports(sys.argv[1:])
        lease = hold_cli_controller_lease(bridge_port=bridge_port)
        if any(arg == '--resume' or arg.startswith('--resume=') for arg in sys.argv[1:]):
            sys.argv.extend(['--bridge-port', str(bridge_port), '--mcp-port', str(mcp_port)])
        return lease
    except (RuntimeError, ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from None


def claim_agent_label(cfg, args):
    """拿住这次的智能体标签直到主控退出；别的主控正在用时，在连接游戏、动容器之前就退出。"""
    from .game_process import hold_agent_label
    if args.no_agent:
        return
    try:
        hold_agent_label(cfg.agent, cfg.knowledge_profile == 'explore')
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    sys.path.insert(0, str(REPO_ROOT))
    run_log.install()   # Held until the run directory exists, then written to its controller.log.
    _controller_lease = claim_controller_lease()  # held until this process exits
    sys.exit(main(claim_agent_label))
