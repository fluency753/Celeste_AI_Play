"""运行配置与本机路径。"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKPOINTS_FILE = REPO_ROOT / "configs" / "checkpoints.json"

CHAPTER_NAMES = {
    "Celeste/0-Intro": "序章",
    "Celeste/1-ForsakenCity": "1 被遗弃之城",
    "Celeste/2-OldSite": "2 旧址",
    "Celeste/3-CelestialResort": "3 天空度假村",
    "Celeste/4-GoldenRidge": "4 黄金山脊",
    "Celeste/5-MirrorTemple": "5 镜之神殿",
    "Celeste/6-Reflection": "6 映像",
    "Celeste/7-Summit": "7 顶峰",
    "Celeste/8-Epilogue": "终章",
    "Celeste/9-Core": "8 核心",
    "Celeste/LostLevels": "9 告别",
}

# 章节编号（菜单宏与 --chapters 用的地图编号）→ 章节 SID
CHAPTER_SIDS = {i:'Celeste/'+name for i,name in enumerate([
    '0-Intro','1-ForsakenCity','2-OldSite','3-CelestialResort','4-GoldenRidge',
    '5-MirrorTemple','6-Reflection','7-Summit','8-Epilogue','9-Core','LostLevels'])}


SIDES = ("A", "B", "C")
# 有 B／C 面的官方章节（内部编号）：1～7 与核心（9）。序章、终章是插曲（Interlude），告别只有 A 面
SIDE_CHAPTERS = (1, 2, 3, 4, 5, 6, 7, 9)


def chapter_name(sid: str) -> str:
    return CHAPTER_NAMES.get(sid, sid or "?")


def chapter_name_by_id(chapter: int, side: str = "A") -> str:
    """章节名；B／C 面在后面加"B 面"（A 面与原来相同，例如"4 黄金山脊"、"4 黄金山脊 B 面"、"8 核心 C 面"）。"""
    name = chapter_name(CHAPTER_SIDS.get(chapter, f"第 {chapter} 号章节"))
    return name if (side or "A") == "A" else f"{name} {side} 面"


def read_chapter_areas(path: Path = CHECKPOINTS_FILE) -> list[dict]:
    """Read the official chapter and checkpoint metadata exported by the bridge."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    areas = data.get("areas") if isinstance(data, dict) else None
    return [area for area in areas if isinstance(area, dict)] if isinstance(areas, list) else []


def _chapter_numbers() -> dict[int, int]:
    """CLI 兼容缺少编号的旧导出。控制台显示的章号直接取导出值。"""
    numbered = {area["id"]: area["chapter_number"] for area in read_chapter_areas()
                if area.get("id") in CHAPTER_SIDS and type(area.get("chapter_number")) is int
                and area["chapter_number"] > 0}
    if numbered:
        return numbered
    # 旧的原版命令按游戏章节顺序，跳过序幕和尾声两个插曲。
    return {chapter: i for i, chapter in enumerate((c for c in CHAPTER_SIDS if c not in (0, 8)), 1)}


def chapter_number(chapter: int) -> int | None:
    """选章面板用的章节编号，插曲没有章节编号。"""
    return _chapter_numbers().get(chapter)


def side_code(chapter: int, side: str) -> str:
    """用于命令和交流的章节简称，如 4A、8C。"""
    number = chapter_number(chapter)
    if number is None:
        raise ValueError(f"地图编号 {chapter} 对应的章节没有游戏内章节编号")
    return f"{number}{side}"


def parse_chapter_item(text: str) -> tuple[int, str]:
    """--chapters 的一项 → (内部章节编号, 面)。纯数字是内部编号（A 面，与原来相同）；带面写法按游戏里的章节序号，
    不分大小写。序幕、尾声没有章号，仍用内部编号 0、8。"""
    item = str(text).strip()
    if item.isdigit():
        return int(item), "A"
    head, side = item[:-1].strip(), item[-1:].upper()
    if not head.isdigit() or side not in SIDES:
        raise ValueError(f"--chapters 的 {item!r} 不对：写成章节编号（如 4）或章节序号加面（如 4B、8C）")
    number = int(head)
    chapter = next((area for area, chapter_no in _chapter_numbers().items() if chapter_no == number), None)
    if chapter is None or (side != "A" and chapter not in SIDE_CHAPTERS):
        raise ValueError(f"--chapters 的 {item!r} 不对：没有相应的游戏章号或面别。序幕和尾声用内部编号 0、8")
    return chapter, side


def load_dotenv(path: Path) -> dict[str, str]:
    """读取 KEY=VALUE 形式的 .env；忽略注释与空行，兼容带 BOM 的 UTF-8。"""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


PROVIDERS = REPO_ROOT / "configs" / "providers.json"
LOCAL_PROVIDERS = REPO_ROOT / "configs" / "local.providers.json"   # 本机覆盖（不入库）：密钥文件的位置等


def load_provider(name: str) -> dict:
    """模型提供方的设置（configs/providers.json，本机的 configs/local.providers.json 覆盖同名项）。"""
    from .session_store import load_json

    merged: dict = {}
    for path in (PROVIDERS, LOCAL_PROVIDERS):
        try:
            data = load_json(path, encoding='utf-8-sig')
        except (OSError, ValueError):
            continue
        if isinstance(data.get(name), dict):
            merged.update(data[name])
    if not merged:
        raise SystemExit(f"未知的模型提供方 {name!r}：见 configs/providers.json")
    merged["name"] = name
    return merged


def key_file_path(key_file: str) -> Path:
    """key_file 的实际位置：展开 ~ 与环境变量；相对路径按仓库根目录算（控制台保存的密钥写成
    configs/local.keys/<标识>.key，仓库目录整体搬走也不失效；主控本来就在仓库根目录运行）。"""
    path = Path(os.path.expandvars(os.path.expanduser(key_file)))
    return path if path.is_absolute() else REPO_ROOT / path


# 第三方提供方的密钥以哪个环境变量交给容器里的 Claude Code。
KEY_VARS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")


def provider_key_var(provider: dict) -> str:
    """密钥传给 Claude Code 用的环境变量名。默认 ANTHROPIC_AUTH_TOKEN：请求头是 Authorization: Bearer，兼容 Anthropic
    接口的第三方平台（DeepSeek 等）都这样认；Anthropic 官方接口按 API 密钥计费时写 "key_var": "ANTHROPIC_API_KEY"，
    请求头是 x-api-key（官方接口不收 Bearer 形式的 API 密钥）。"""
    name = str(provider.get("key_var") or "ANTHROPIC_AUTH_TOKEN")
    if name not in KEY_VARS:
        raise SystemExit(f"{provider.get('label') or provider.get('name')} 的 key_var 只能是 {' 或 '.join(KEY_VARS)}，现在是 {name!r}")
    return name


def load_api_key(provider: dict) -> str:
    """第三方提供方的 API 密钥：先看环境变量 key_env，再读本机 key_file（只含密钥，或 KEY=VALUE 形式的 .env）。
    密钥只在内存里传给容器，不写进任何文件、日志或命令行。"""
    env_name = provider.get("key_env") or ""
    if env_name and os.environ.get(env_name):
        return os.environ[env_name].strip()
    key_file = provider.get("key_file") or ""
    if key_file:
        path = key_file_path(key_file)
        if not path.is_file():
            raise SystemExit(f"找不到 {provider['name']} 的密钥文件（configs/local.providers.json 的 key_file）")
        text = path.read_text(encoding="utf-8-sig").strip()
        if "=" in text:
            values = load_dotenv(path)
            text = values.get(env_name) or next(iter(values.values()), "")
        if text:
            return text.strip()
    raise SystemExit(f"缺少 {provider['name']} 的 API 密钥：在 configs/local.providers.json 里把 "
                     f'{{"{provider["name"]}": {{"key_file": "密钥文件的路径"}}}} 写好，或设置环境变量 {env_name}')


def find_claude_exe() -> str:
    found = shutil.which("claude")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    if candidate.exists():
        return str(candidate)
    raise FileNotFoundError("找不到 claude 可执行文件，请先安装 Claude Code（见使用说明 2.1 节）")


def find_docker_exe() -> str:
    """Docker Desktop 装好后，已打开的终端里 PATH 可能还没更新，所以再找几个默认安装位置。"""
    found = shutil.which("docker")
    if found:
        return found
    candidates = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        candidates += [Path(local) / "Programs" / "DockerDesktop" / "resources" / "bin" / "docker.exe",
                       Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    raise FileNotFoundError("找不到 docker 可执行文件，请先安装 Docker Desktop（见使用说明 2.3 节）")


SAVE_CONTEXT_AUTOCOMPACT = "500000"   # 开了节省上下文、又没有另外设置时 Claude Code 的自动压缩窗口


AUTOCOMPACT_SOURCES = {"run": "本次运行", "model": "模型", "provider": "提供方", "save_context": "节省上下文"}


def autocompact_choice(cfg) -> tuple[str | None, str | None]:
    """实际传给 Claude Code 的 --autocompact 与它的来源（docs/开发/设置分层.md 的优先顺序）：
    本次运行设置的（"run"）> 模型档案（"model"，providers.json 模型行的 autocompact）> 提供方（"provider"）
    > 开了节省上下文时的 500000（"save_context"）> 不传（None：Claude Code 默认）。
    Claude Code 取它与模型最大上下文中较小的一个，上下文不到 50 万的模型不受影响。"""
    from .model_profile import model_autocompact, saved_choice
    if getattr(cfg, "autocompact", None):
        return str(cfg.autocompact), "run"
    if entry := saved_choice(cfg, 'autocompact'):
        return entry['value'], None if entry['source'] == 'default' else entry['source']
    if value := model_autocompact(cfg):
        return value, "model"
    if value := (getattr(cfg, "provider_info", None) or {}).get("autocompact"):
        return str(value), "provider"
    if getattr(cfg, "save_context", False):
        return SAVE_CONTEXT_AUTOCOMPACT, "save_context"
    return None, None


def autocompact_window(cfg) -> str | None:
    """实际传给 Claude Code 的 --autocompact（来源见 autocompact_choice）。"""
    return autocompact_choice(cfg)[0]


def compact_budget(cfg) -> int | None:
    """自动压缩窗口是具体数值时返回它（auto 或不传时 None）。Claude Code 报告的 contextWindow 是模型的最大上下文，
    不是压缩窗口：笔记提醒的百分比与 HUD 的上下文警示要取两者中较小的，否则窗口设小以后提醒永远等不到。"""
    value = autocompact_window(cfg)
    return int(value) if value and value.isdigit() else None


@dataclass
class RunConfig:
    agent: str                      # 智能体标签，如 opus5.5
    save: str                       # 存档名，如 test
    model: str                      # Claude Code 模型别名：opus / fable；第三方提供方写它的模型名
    provider: str = "anthropic"     # 模型提供方（configs/providers.json）：anthropic 用 Claude 订阅令牌，其他用本机保存的 API 密钥
    provider_info: dict | None = None  # load_provider(provider) 的结果
    engine: str = "claude"          # claude：原有执行器；codex：原生 app-server + 客户端沙箱工具
    codex_player_login: bool = False  # 使用本项目的持久 player 登录，工作区数据仍单独保存
    effort: str = "high"
    bridge_port: int = 47774
    mcp_port: int = 47780
    max_minutes: float = 240.0      # 现实时间上限（宽松；主要指标是游戏内计时）
    pause_callback_command: str = ''  # 本机可选的阻塞／错误通知命令，不发给 Player
    finish_callback_command: str = ''  # 本机可选的试玩结束通知命令，不发给 Player
    max_frames_per_act: int = 600   # 单次 act 最多推进的帧数（速通模式；探索模式用 explore_act_frames，见 modes.act_frame_cap）
    min_frames_per_act: int = 1     # 单次 act 最少推进的帧数（两种模式；不超过上限，见 modes.act_frame_min）
    play_speed: int = 1             # 智能体动作块的推进速度（1 = 实时 60 帧/秒）
    auto_speed: int = 1             # 转场、剧情、重生等自动推进段的速度（1 = 与原版一致；大于 1 只用于调试）
    skip_enter: bool = False        # 已在关卡内时跳过菜单宏
    create_save: bool = False       # 显式新建空存档；只用于首次进档，不用于续跑或换章
    allow_chapter_reset: bool = False  # 允许菜单重启章节、未通关返回地图/保存退出
    action_permissions: dict | None = None  # canonical 三权限；None 仅用于兼容旧总开关
    full_control: bool = False      # 速通模式：开放全部游戏操作（三项权限固定允许、全部按键），只拦设置类子菜单（run.py 按模式设定）
    allow_detour: bool = False      # 计划外地图：章节／顺序范围下允许 agent 自行去别的已解锁官方地图，计划不变（见 detour.py）
    save_slot: int | None = None    # 存档身份由槽位决定，名称可以重复
    cutscene_mode: str = 'auto'     # auto 自动跳过；agent 自行决定观看、推进或跳过
    map_task: dict | None = None
    play_scope: str = 'chapter'     # chapter / campaign / visited; independent of stop goals
    completion_policy: str = 'stop'  # stop at the end of the plan, or continue exploring
    visited_maps: list | None = None  # fixed SID + side permission snapshot, bound to save_slot
    chapter: int | None = None      # 菜单宏进入的章节编号；None = 选章页当前章节
    chapters: list[int] | None = None  # 依次通关的章节（如 [0, 1, 2]）：一章完成后主控自动进入下一章，智能体接着玩
    plan: list | None = None           # 按段通关（--segments）：依次要玩的各截（segments.Piece）；None = 按 chapters 整章
    checkpoints: dict = field(default_factory=dict)  # 检查点表（segments.load_table / 桥接 areas）
    resume_pending: bool = False       # 续跑：上次在两截之间中断（这一截已完成、还没换到下一截）
    resume_completion_pending: bool = False  # agent 尚未自行确认结算、返回选章地图
    resume_practice_map: tuple[str, str] | None = None
    speedrun_target_ticks: int | None = None
    speedrun_summit_epilogue: bool = False
    speedrun_record_on_demand: bool = False
    external_player: str | None = None  # Existing desktop chat driving the local MCP endpoint
    external_player_wake: bool = False
    resume_detour_classifying: bool = False  # 从前次统计恢复的分类事实，不授予新的绕行入场许可
    resume_segment: int | None = None  # 续跑：上次在当前这一截里已经走到的段
    runtime: str = "container"      # Legacy CLI/profile field. Environment selection is resolved in execution.py.
    environment: str | None = None
    host_retry_token_file: Path | None = None
    image: str = "celeste-agent:0.1"
    autocompact: str | None = None   # Claude Code 自动压缩的窗口：None 用默认，"auto" 或 100000~1000000 的 token 数
    seccomp_unconfined: bool = True  # 容器内 Bash 沙箱（bubblewrap）需要创建命名空间，Docker 默认的 seccomp 配置不允许
    study: bool = True               # 开始游玩前先读完知识库（只在容器运行方式下生效：本机方式没有 Read 工具）
    study_minutes: float = 60.0      # 准备阶段上限；到时自动开始计时并开放游戏工具
    max_usage: float | None = None   # 可选：5 小时或 7 天窗口的用量到这个比例就提前暂停；None = 用到额度真正用完
    quota_wait: bool = True          # 额度用完（或到 max_usage）时等重置后接着同一个会话；False 则直接停止
    ref_workspaces: list = field(default_factory=list)  # 只读挂到容器 /ref/<标签> 的其他智能体工作区（workspaces/<标签>）
    free_target: bool = False        # 速通整章、通关后继续时，智能体可用 switch_target 自己切换目标章节与面
    console_unlock: bool = False     # 智能体可用 console_command 执行只放行解锁（cheat）与心数（hearts）的控制台命令
    host_memory_limit_gb: float | None = None  # 可选：本机物理内存总用量上限（含其他进程）；设了就把本机内存写进工作区、超过时提醒智能体，不暂停
    quota_wait_max_h: float = 24.0   # 重置还要等更久时直接停止
    quota_wait_cap_s: float | None = None  # 只用于测试：等待额度的最长秒数
    net_wait: bool = True            # 模型服务不可用（含 Codex 容量不足）时保留接管，等待后重试原会话
    net_wait_max_h: float = 24.0     # 连续等这么久仍连不上就结束本次运行（之后可 --resume 续跑）
    net_retry_attempts: int = 4      # Claude Code 因连接类错误重试到第几次时认定断网（之前的几次交给它自己重试）
    net_probe_s: float = 15.0        # 等待期间多久探测一次能否连上模型接口
    net_wait_cap_s: float | None = None  # 只用于测试：每次网络等待的最长秒数
    pause_limit: bool = False        # 主控模拟硬预算（--limit-planning），不限制工作区程序
    rounds_per_room: int = 3         # 一屏大小（320×180，1A 第一个房间）的新房间存入的规划轮次；大房间按 room_scale 放大
    room_scale: float = 2.0          # 房间的长、高每变成这么多倍，存入的轮次乘这么多（2 = 与面积成正比），向上取整
    death_bonus: int = 1             # 在游戏里死亡一次补的规划轮次
    playback: bool = True            # 执行前把这次规划里模拟器推演过的路线画进游戏（规划回放，见 playback.py）
    native_continuation: bool = False
    playback_ratio: int = 100        # 每多少条推演画一条路线（线条数随推演条数等比增长）
    playback_min_tracks: int = 40    # 每一轮至少画几条（推演少于这个数时全画）
    playback_stream_interval_s: float = 1.0  # 搜索中预览的采样间隔；0关闭
    playback_stream_clip_s: float = 1.5      # 单次增量预览时长上限，不按房间面积放大
    playback_speed: float = 3.0      # 回放倍速：每个画面帧推进几帧游戏时间（所有轮次相同）
    playback_recolor: float = 8.0    # 线走到头定下结果后（死亡变红、金色变金）从终点往起点变色的传导倍速
    playback_stagger_s: float = 0.8  # 一轮里各条路线按推演先后陆续出场的时间跨度（秒）
    playback_round_s: float = 1.5    # 一轮回放的最长时长（以 1A 第一间、一屏 320×180 的房间为准；房间面积是它的几倍就乘几倍）；
                                     # 按 playback_speed 画会超过时，这一轮整体按比例加速，在这个时长内画完
    thought_lead_s: float = 0.4      # 每段动作推进之前等 HUD 换上新的解说（游戏冻结着，录像里不占时间）
    sim: bool = False                # 速通预置模拟器：不限额时 Claude 直接调用 /sim；开 pause_limit 时改为主控限额预测（sim_mode.py）
    sim_relay: bool = False          # 不限额速通保留 /sim 接口，由主控持有实际模拟器
    sim_assist: bool = False         # 新手模式的限额模拟：后台持有模拟器，真实试玩赚取体力
    knowledge_profile: str = "full"  # explore：精简入门资料和独立工作区；full：原有速通资料（由 mode 决定，见 modes.py）
    mode: str = "speedrun"           # 速通模式 speedrun / 探索模式 explore（互斥）；直播模式是 live，可以和任一个叠加
    record: bool = True              # OBS 录屏：主控自己启动 OBS（没在运行时）并锁步录制，结束时关掉它启动的 OBS
    continuous_music: bool = False   # 直播：冻结逻辑时继续播放音乐，仅暂停音效
    recording_mode: str = 'continuous'  # CLI new runs default chapter; legacy/direct integrations retain behavior.
    freeze_chapter_select: bool = False
    freeze_file_select: bool = False
    freeze_main_menu: bool = False
    live: bool = False               # 直播模式（--live）：网页 HUD、解说计时 10 秒、可按用户要求退出关卡；narrate 在所有模式都有
    hud_mod: bool = False            # HUD 以 MOD 形式画在游戏画面里（overlay/modhud.py；不开直播时默认开）
    collision_image: str | None = None  # 工具结果里附碰撞图：always 每次 / room 只在进新房间与 observe 时 / off 不附；
                                        # None = 默认 room（只在进房与 observe 时）。工作区里每次照样写图
    formal_thought: bool = False     # 仅录制解说（--formal-thought，默认关）：冻结期间 narrate 写控制台解说，只进控制台；
                                     # act 的 thought 是录制解说，写一句给观众的对外播报，游戏内 HUD 只显示当前这一句
    save_context: bool = False       # 节省上下文（--save-context；新运行默认开，续跑沿用原运行，没记过的旧运行按关）：
                                     # act 结果省略每次都一样的部分；程序一节建议精简输出；Claude 的自动压缩窗口默认 50 万
    notes_warn_percent: int = 60    # 本周期未观察到笔记更新且上下文超过此百分比时提醒；0关闭前置提醒
    live_remind_s: float = 30.0      # 解说计时：思考累计这么多秒没有公开解说，在下一次工具调用时提醒（由可调参数 remind_s / remind_live_s 决定）
    # 以下是可调参数（orchestrator/tuning.py，命令行 --tune 名称=值）；默认值就是一直以来的数值
    thought_max_chars: int = 120     # act 的 thought 与 narrate 的长度上限
    thought_max_hanzi: int = 30      # Claude Code 执行器：thought 与 narrate 的汉字数上限（英文术语不计，见 orchestrator/thought.py）
    thought_temp_max_hanzi: int = 120  # 开了"仅录制解说"时：Claude Code 执行器 narrate（控制台解说）的汉字数上限
    remind_s: float = 30.0           # 解说提醒间隔（不开直播）
    remind_live_s: float = 10.0      # 解说提醒间隔（直播）
    bash_default_s: int = 300        # Claude Code 的 Bash 不写 timeout 时的上限（速通模式）
    bash_max_s: int = 600            # Bash 写了 timeout 时最多能到多久（速通模式）
    retry_max: int = 5               # 计划文件 retry.max 的上限
    retry_timeout_max_s: float = 60.0  # 计划文件 retry.timeout_s 的上限
    explore_program_s: int | None = 120  # 探索模式：单次规划程序（Bash）最长秒数；None = 不限时
    explore_program_runs: int | None = None  # 旧配置兼容，不再限制工作区操作
    agent_cpus: int = os.cpu_count() or 1   # 探索模式：自写程序最多用几个 CPU 核（写进提示词；容器按它设置 cpuset），默认本机核数
    agent_cpus_effective: int | None = None  # 容器实际能用的核数（apply_cpu_limit 设置，写进提示词）
    explore_act_frames: int = 600    # 探索模式：单次 act 最多推进的帧数
    explore_search_frames: int | None = None  # 探索模式：自写模拟器与搜索程序每次最多推演的帧数（只写进提示词）；None = 不限
    stiffness: bool = False          # 探索模式的思考僵直（--stiffness）：冻结期间的思考与工具时间按比例变成下一次 act 前的僵直
    token_drift: bool = False        # 探索模式：按新增输出 token 推进保持最后输入的游戏帧
    tokens_per_frame: int = 500
    stiff_unit_s: float = 150.0      # 思考僵直：计时单位（思考、工具时间各自满一份才开始僵直，之后按比例）
    stiff_think_s: float = 0.2       # 每份思考时间的僵直秒数
    stiff_tool_s: float = 0.4        # 每份工具时间（Bash 程序、观测等）另外僵直的秒数
    stiff_max_s: float | None = None  # 一次冻结最多僵直多少秒；None = 不另设上限（仍受单次推进上限约束）
    assist_capacity: int = 100       # 探索模式的限额预测：体力上限
    assist_initial: int = 60         # 初始体力
    assist_regen_frames: int = 60    # 真实操作每多少个移动帧恢复 1 点
    assist_regen_per_min: int = 20   # 每分钟最多恢复几点
    assist_room_bonus: int = 15      # 首次进入新房间奖励（起始房间不奖励）
    assist_cost_base: int = 2        # 每次预测的花费 = 基础 + 向上取整(总帧数 / assist_cost_frames) + 每条额外候选 × assist_cost_extra
    assist_cost_frames: int = 60
    assist_cost_extra: int = 2
    assist_max_candidates: int = 6   # 每次最多几条候选
    assist_max_frames: int = 360     # 每条最多预测几帧
    assist_max_total: int = 600      # 每次合计最多预测几帧
    tuning: dict = field(default_factory=dict)   # 与默认值不同的可调参数（记进 run_state，续跑沿用）
    kb_deny: list = field(default_factory=list)  # 不给智能体看的知识库文件（知识库内的相对路径；控制台的"知识库"页）
    kb_allow: list = field(default_factory=list)  # 探索模式额外开放的速通知识库文件（speedrun/<kb 内路径>，挂在 /kb/speedrun/ 下）
    kb_required: dict[str, bool] = field(default_factory=dict)
    # 本机追加的资料目录（例如某个系列赛自己加的资料，放在 local/ 下、不入库）：里面的文件加进挂给智能体的 /kb，
    # 与默认知识库同名的文件覆盖默认版本。空字符串表示不追加。命令行 --kb-extra，续跑沿用
    kb_extra: str = ""
    # 用哪份配置（控制台的"配置"，orchestrator/profiles.py）："local" = 本机原有设置（命令行不写 --profile 时）。
    # kb_overlay 是这份配置的知识库修改目录（没有修改时为空）：挂给智能体的 /kb 要合并它
    profile: str = "local"
    kb_overlay: str = ""

    @property
    def third_party(self) -> bool:
        """非 Anthropic 的提供方：用 API 密钥，经它兼容 Anthropic 的接口运行同一个 Claude Code。"""
        return self.provider != "anthropic"

    @property
    def provider_domains(self) -> list[str]:
        return list((self.provider_info or {}).get("allowed_domains") or [])

    @property
    def provider_host_ports(self) -> list[int]:
        """第三方提供方要连的宿主机端口（例如本机的接口转换网关）；防火墙除了主控端口另外放行这些。"""
        return [int(p) for p in (self.provider_info or {}).get("allowed_host_ports") or []]

    @property
    def images(self) -> bool:
        """观测里附不附截图（只支持文字的模型关掉，观测里另有字符地图与精确数据）。
        模型档案（模型行的 images）优先于提供方的 images。"""
        from .model_profile import model_images
        row = model_images(self)
        return row if row is not None else bool((self.provider_info or {}).get("images", True))

    @property
    def workspace_dir(self) -> Path:
        """智能体的工作区：按智能体标签区分，跨存档、跨运行保留（test 存档上准备的程序可以带进正式挑战）。"""
        tag = self.agent + ("-explore" if self.knowledge_profile == "explore" else "")
        return REPO_ROOT / "workspaces" / tag

    @property
    def kb_source(self) -> Path:
        """模式专属源码目录；实际挂载使用含共享资料的 kb_dir 固定快照。"""
        from .kb_layout import enabled
        root = REPO_ROOT / 'kb'
        if enabled(root):
            return root / ('explore' if self.knowledge_profile == 'explore' else 'speedrun')
        return root / 'explore' if self.knowledge_profile == 'explore' else root

    @property
    def kb_extra_dir(self) -> Path | None:
        """本机追加资料的目录（相对路径按仓库根目录算）；没有追加时为 None。"""
        if not self.kb_extra:
            return None
        path = Path(self.kb_extra)
        return path if path.is_absolute() else REPO_ROOT / path

    @property
    def kb_overlay_dir(self) -> Path | None:
        """这份配置的知识库修改目录（结构与仓库 kb/ 相同）；没有修改时为 None。"""
        return Path(self.kb_overlay) if self.kb_overlay else None

    @property
    def kb_view(self) -> bool:
        """新布局总是合成视图；兼容旧布局时仅过滤、覆盖或追加需要副本。"""
        from .kb_layout import enabled
        return bool(getattr(self, '_kb_bound_view', None)) or enabled(REPO_ROOT/'kb') or bool(
            self.kb_deny or self.kb_extra or self.kb_allow or self.kb_overlay or self.kb_required)

    @property
    def kb_dir(self) -> Path:
        """本次只读挂载目录；首次 prepare_view 固定后不随源码更新而切换。"""
        if getattr(self, '_kb_bound_view', None) is not None:
            from .kb_layout import binding_key
            if self._kb_bound_settings != binding_key(self):
                raise ValueError('本次知识库快照已固定；知识范围或工具环境变更需新建会话')
            return self._kb_bound_view
        if self.kb_view:
            from .kb_layout import enabled, view_key
            if enabled(REPO_ROOT/'kb'):
                return REPO_ROOT/'local/kb_views'/self.workspace_dir.name/view_key(self, REPO_ROOT/'kb')
            return REPO_ROOT / "local" / "kb_views" / self.workspace_dir.name
        return self.kb_source

    @property
    def sim_dir(self) -> Path:
        """预置模拟器的发布目录（只在本机，不入库）：不限额时只读挂到 Claude 容器的 /sim，限额时只给主控私有 worker 用。"""
        return REPO_ROOT / "sim" / "dist"

    @property
    def budget_seconds(self) -> float:
        return self.max_minutes * 60.0
