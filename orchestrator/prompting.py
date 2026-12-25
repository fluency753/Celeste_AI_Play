"""Shared play, knowledge preparation and resume prompts."""
from dataclasses import dataclass
from pathlib import Path
import re

import json

from .config import REPO_ROOT, chapter_name_by_id
from .kb_study import KbStudy
from .execution import workspace_capabilities
from .modes import act_frame_cap, act_frame_min, collision_image_mode, game_tools, is_explore
from .interface_sections import PART_NAMES, parse_interface

PROMPTS = REPO_ROOT / "orchestrator" / "prompts"


CJK_GAP = re.compile(r"(?<=[\u4e00-\u9fff，。；：、）]) (?=[\u4e00-\u9fff（])")


def remind_text(seconds: float) -> str:
    return "半分钟" if seconds == 30 else f"{seconds:g} 秒"


# 速通模式的系统提示词里逐个列出本次注册的游戏工具（随直播、剧情、限额预测等设置变化，见 modes.game_tools）
TOOL_NOTES = {
    "observe": '获取新观测，可有界等待已核实的过渡；detail="time"只查询计时与各时长目标已用／剩余',
    "act": "推进若干帧",
    "narrate": "思考时更新观众看到的一句解说，不推进游戏",
    "set_effort": "调整你自己的推理强度",
    "stop_run": "分类报告任务阻塞，按工具回执完成确认后才暂停试玩",
    "request_map_entry": "按游戏实际 SID 和 mode 申请一个具体的范围外地图，等待用户决定",
    "finish_goal": "用户交代的整次任务已达成且无自动停止条件时，提交目标与依据，正常结束试玩",
    "exit_level": "用户要求返回地图时离开当前关卡并继续任务；仅明确结束整次试玩才设finish_run=true",
    "cutscene": "在剧情决策点尝试跳过或继续观看，在真实输入节点推进或选择",
    "simulate": "花模拟体力预测短路线",
    "travel": "请主控代为换到已解锁章节 A 面的检查点（计划外地图开着时才有）",
    "goto_room": "查询或直达当前目标地图内有重生点的房间",
    "practice_savestate": "未录制练习中保存或恢复真实游戏状态",
    "start_speedrun_recording": "准备好输入后，在选章开启正式速通录像",
    "switch_target": "切换本次速通的目标章节与面，之后自己从选章界面进入",
    "console_command": "执行只放行解锁关卡与心数的游戏控制台命令",
}
CN_COUNT = {1: "一", 2: "两", 3: "三", 4: "四", 5: "五", 6: "六", 7: "七", 8: "八", 9: "九"}


def game_tool_list(cfg) -> str:
    from .thought import temp_thoughts
    notes = dict(TOOL_NOTES)
    if temp_thoughts(cfg):     # 开了“仅录制解说”：narrate 写的是控制台解说
        notes["narrate"] = "思考时写控制台解说（显示在控制台），不推进游戏"
    items = [f"`{name}`（{notes.get(name, '见工具说明')}）" for name in game_tools(cfg)]
    listed = items[0] if len(items) == 1 else "、".join(items[:-1]) + "和 " + items[-1]
    return f"游戏工具有{CN_COUNT.get(len(items), str(len(items)))}个：{listed}。"


def auto_handling(cfg) -> str:
    """Current playback facts; agent responsibilities live in one section."""
    text = '默认输入的转场、死亡与重生由主控推进。'
    if getattr(cfg, 'cutscene_mode', 'auto') == 'agent':
        return ('默认输入的转场可由主控推进。死亡或房间重试后的重生先交回控制：普通死亡可显式用 act 的 C 确认缩短部分动画，'
                '也可选择 observe / cutscene(watch) 有界等待，主控不代按确认。当前剧情的操作责任与结算边界见“剧情与任务边界”。')
    return text + ('当前为主控托管模式。主控负责计划选关、剧情推进或跳过以及结算。'
                   '主控交回确认界面时按最新观测处理，可用 act 发 C。')


def explore_program_rule(cfg) -> str:
    """探索模式提示词里单次程序时长的一句（explore_program_s 为 None 时不限时）。"""
    from .tuning import seconds_text
    seconds = getattr(cfg, "explore_program_s", 120)
    return ("单次规划程序不限时长；" if seconds is None
            else f"每条程序命令（含编译）最多 {seconds_text(seconds)}，超时就被结束；")


def cpu_rule(cfg) -> str:
    """探索模式提示词里最多可以用几个 CPU 核的一句：容器实际能用的核数（apply_cpu_limit 设置后），
    否则是可调参数 agent_cpus（默认本机的核数）。"""
    from .tuning import HOST_CPUS
    cpus = getattr(cfg, "agent_cpus_effective", None) or getattr(cfg, "agent_cpus", None) or HOST_CPUS
    return f"本次最多可以用 {cpus} 个核，用几个按实际环境决定"


# 解说的语气（用户要求）：不必一直冷静理智，可以带情绪。两种执行器都有；提示词与 act、narrate 的说明里都写
THOUGHT_MOOD = '语气自然，可以表达情绪，不必刻意表演。'
THOUGHT_MOOD_SHORT = "语气不必一直冷静理智，可以自然带点情绪，但不要夸张。"


def thought_brief_rule(cfg) -> str:
    """提示词里解说汉字数的一句（上限见 orchestrator/thought.py 的 hanzi_limit）；
    不限时为空（Codex 执行器的模型档案没写时）。开了"仅录制解说"时只说 act 的 thought（录制解说），控制台解说的字数写在 formal_thought_rule 里。"""
    from .thought import hanzi_limit, temp_thoughts
    n = hanzi_limit(cfg)
    if n is None:
        return ""
    if temp_thoughts(cfg):
        return f"act 的 thought（录制解说）尽量简短，汉字不超过 {n} 个（英文术语不计）。"
    return f"解说尽量简短，汉字不超过 {n} 个（英文术语不计）。"


def temp_thought_where(cfg) -> str:
    """控制台解说显示在哪里：游戏内 HUD 只显示录制解说；用网页 HUD（直播或 --no-hud-mod）时它的历史一栏也会列出控制台解说。"""
    if getattr(cfg, "hud_mod", True):
        return "显示在控制台，不替换游戏画面上的录制解说"
    return "显示在控制台和网页 HUD 的历史里，不替换录制解说"


def formal_thought_rule(cfg) -> str:
    """开了"仅录制解说"（--formal-thought）时提示词里的说明；没开时为空（提示词与原来完全相同）。"""
    from .thought import hanzi_limit, temp_thoughts
    if not temp_thoughts(cfg):
        return ""
    n = hanzi_limit(cfg, temp=True)
    where = temp_thought_where(cfg)
    temp = (f"冻结期间的 narrate 与公开 commentary 是控制台解说，{where}。" if n is None else
            f"冻结期间用 narrate 写的是控制台解说，{where}；每条汉字不超过 {n} 个"
            "（英文术语不计），换了一个判断时再更新一句结论。")
    return ("本次开启了“仅录制解说”：游戏画面的 HUD 上只显示每次 act 的 thought（录制解说）。"
            "它是给观众的一句对外播报，写结论即可，不需要复述你的推理过程。" + temp)


SAVE_CONTEXT_ACT = ("本次开启了节省上下文，act 结果更简短：轨迹不写列名（列依次为帧、x、y、vx、vy、状态、冲刺、着地）；"
                    "实体只列起止位置不同的、按位移从大到小，其余只计数；没有僵直时不写僵直说明。"
                    "同一房间里还省略每次都一样的部分：{file}不列可选推理强度，不重复本房间范围；"
                    "Madeline 只写与默认不同的项（体力满、不贴墙、不下蹲、可操作时不写；剩余帧数只列不为 0 的）。"
                    "进新房间时和 observe 照常给全。")
SAVE_CONTEXT_MARK = "结果更简短：轨迹不写列名"   # 登记的 act 说明里有这句，说明它已经是现在的节省上下文格式
SAVE_CONTEXT_FILE = ("观测文件 /workspace/game/latest_obs.json 只写帧号和快照编号前 8 位（observe 区域精查也接受这个前缀；"
                     "碰撞数据覆盖不完整时才写明缺什么），")
SAVE_CONTEXT_PRINT = ("节省上下文：能合并的操作放进同一次调用（例如编译、运行和查看结果写在一条命令里）；"
                      "程序只打印结论和需要的数字，大块输出写进文件，需要时只读其中一段；"
                      "看地形不必整房打印字符画，用矩形列表或行程编码、只打印关心的区域，"
                      "或直接看碰撞图（/workspace/game/collision.json 的 image）；"
                      "反复用到的长命令写成短脚本再调用；没变化的内容不重复打印。")


def kb_reference_rule(cfg) -> str:
    """知识库里社区资料原文（kb/reference/，不入库、在本机生成）的一句：本机没有或不给看时为空。"""
    root = getattr(cfg, "kb_source", None)
    from .kb_access import KB_ROOT
    from .kb_layout import enabled, CELESTE_SOURCE, LEGACY_CELESTE_SOURCE, canonical_path, collection_exists
    bound = getattr(cfg, '_kb_bound_view', None) is not None
    deny = {canonical_path(name) for name in getattr(cfg, "kb_deny", None) or []}
    source_available = (not is_explore(cfg) and CELESTE_SOURCE not in deny and
                        ((cfg.kb_dir / CELESTE_SOURCE).is_dir() if bound else
                         enabled(KB_ROOT) and collection_exists(KB_ROOT, 'speedrun', CELESTE_SOURCE)))
    source_note = (f'本机《蔚蓝》反编译源码位于 `/kb/{CELESTE_SOURCE}/`。'
                   '可在目录中搜索类名和方法名，再按原路径读取对应文件。') if source_available else ''
    if bound and not source_note and (cfg.kb_dir / LEGACY_CELESTE_SOURCE).is_file():
        source_note = f'本次已绑定的旧知识库快照中，本机《蔚蓝》源码位于 `/kb/{LEGACY_CELESTE_SOURCE}`。'
    if bound:
        root = cfg.kb_dir
    elif enabled(KB_ROOT) and not is_explore(cfg):
        root = KB_ROOT
    if root is None or not (root / "reference").is_dir():
        return source_note
    files = [p for p in (root / "reference").rglob("*") if p.is_file()
             and p.relative_to(root).as_posix() not in deny | {LEGACY_CELESTE_SOURCE}
             and not p.is_relative_to(root / CELESTE_SOURCE)]
    if not files:
        return source_note
    text = "`/kb/reference/` 收录了社区资料原文，可以用 Grep 查技巧名"
    if any(p.suffix.lower() == ".pdf" and "community" in p.parts for p in files):
        text += "；文字版看不到的插图，可以用 Read 打开 `/kb/reference/community/pdf/` 里的原 PDF"
    return " ".join(part for part in (text + "。", source_note) if part)


def speedrun_allow_rule(cfg) -> str:
    """探索模式在控制台知识库页勾选开放了速通知识库的文件时的一句；默认不开放，为空。"""
    allow = [rel for rel in getattr(cfg, "kb_allow", None) or [] if rel.startswith("speedrun/")]
    if not allow or getattr(cfg, "mode", "speedrun") != "explore":
        return ""
    # 按目录归并：同一目录下超过 3 个文件时只写目录与个数，免得长路径重复、重要的文件被截掉
    groups: dict[str, list[str]] = {}
    for rel in sorted(allow):
        folder, _, name = rel[len("speedrun/"):].rpartition("/")
        groups.setdefault(folder, []).append(name)
    items = []
    for folder in sorted(groups, key=lambda d: (d != "", d)):
        names = groups[folder]
        if not folder:
            items += names
        elif len(names) <= 3:
            items += [f"{folder}/{name}" for name in names]
        else:
            items.append(f"{folder}/ 下的 {len(names)} 个文件")
    return f"本次另外开放了速通知识库的 {len(allow)} 个文件（/kb/speedrun/ 下：{'、'.join(items)}），阅读要求以本次必读清单为准。"


def save_context_act(cfg) -> str:
    """开了"节省上下文"（--save-context）时 act 说明里的一段：act 结果省略了什么、省略后怎么读；没开时为空。
    观测文件那句只在有程序能力（正文给观测文件而不是布局）时写。"""
    if not getattr(cfg, "save_context", False):
        return ""
    return SAVE_CONTEXT_ACT.format(file=SAVE_CONTEXT_FILE if workspace_capabilities(cfg).programs else "")


def save_context_print(cfg) -> str:
    """开了"节省上下文"时程序一节的建议（合并调用、程序输出精简、地形不整房打印字符画、长命令写成脚本；
    只是建议，不加限制）。这一节只在有程序能力时出现，两种模式、两种执行器都用；没开时为空。"""
    return SAVE_CONTEXT_PRINT if getattr(cfg, "save_context", False) else ""


def formal_thought_act(cfg) -> str:
    """act 工具说明里 thought 的补充（开了"仅录制解说"时）；没开时为空。"""
    from .thought import temp_thoughts
    if not temp_thoughts(cfg):
        return ""
    return ("\n  本次开启了“仅录制解说”：这里的 thought 是录制解说，游戏画面的 HUD 上只显示它。"
            "它是给观众的一句对外播报，写结论即可，不需要复述你的推理过程；"
            f"冻结期间用 narrate 写控制台解说，{temp_thought_where(cfg)}。")


def thought_temp_limit(cfg) -> str:
    """开了"仅录制解说"时 narrate（控制台解说）说明里的字数。"""
    from .thought import char_cap, hanzi_limit
    n = hanzi_limit(cfg, temp=True)
    return f"{char_cap(cfg, temp=True)} 字以内" if n is None else f"汉字不超过 {n} 个，英文术语不计"


def thought_brief(cfg) -> str:
    """act 工具说明里 thought 后的括注（不限汉字数时为空）。"""
    from .thought import hanzi_limit
    n = hanzi_limit(cfg)
    return "" if n is None else f"（尽量简短，汉字不超过 {n} 个，英文术语不计）"


def thought_limit(cfg) -> str:
    """narrate 工具说明里 thought 的字数：有汉字数上限时写它，不限时（Codex 默认）写总长度上限。"""
    from .thought import hanzi_limit
    n = hanzi_limit(cfg)
    return (f"{getattr(cfg, 'thought_max_chars', 120)} 字以内" if n is None
            else f"尽量简短，汉字不超过 {n} 个，英文术语不计")


def explore_search_rule(cfg) -> str:
    """探索模式提示词里自写模拟器与搜索程序推演帧数的一句（explore_search_frames 为 None 时不写）。"""
    if not workspace_capabilities(cfg).programs:
        return ""
    frames = getattr(cfg, "explore_search_frames", None)
    if frames is None:
        return ""
    waits = ("等着执行的思考僵直帧不计入，自己加的等待帧计入" if getattr(cfg, "stiffness", False)
             else "自己加的等待帧也计入")
    return (f"自写的模拟器或搜索程序每次推演最多 {frames} 帧：从游戏里当前的真实状态算起，往后总共最多推演 {frames} 帧"
            f"（{waits}）；不能把模拟出来的中间状态（上一段搜索的终点、导出再导入的模拟终态）当作新的起点接着往后推、"
            f"拼成更长的路线。{frames} 帧内走不完的，先执行推演好的这一段，停下后从新的真实状态再推演。")


def stiffness_rule(cfg) -> str:
    """探索模式开了思考僵直（--stiffness）时提示词里的说明；没开时为空。数字来自可调参数 stiff_unit_s 等。"""
    if getattr(cfg, 'token_drift', False):
        return (f"Token 推进已开启：模型每新增 {cfg.tokens_per_frame} 个输出 token，游戏保持最后真实输入推进1帧，余数滚存；输出总量包含推理，不重复计算。"
                "按运行时用量通知分批结算，不是逐token实时；不受act帧数上下限影响。用户HUD暂停、服务等待、压缩、知识库准备和聊天不计费。"
                "你打开游戏暂停或日志菜单时仍计费，待补帧数会累积；取消暂停后先补推进，再返回新观测，原计划剩余输入不自动继续。"
                "重试、用户暂停及续跑不会清除已有欠帧。菜单期间沿用暂停前输入格式；未发生死亡时使用暂停前最后一帧的游戏按键。"
                "游戏可能在你规划或运行工具期间改变，请以最新帧号与观测为准，长思考前尽量停在保持当前输入也安全的位置。"
                "act 或 Token 触发死亡时会清空死前按键，后续 Token 和未执行余额用空输入推进死亡动画及重生后的等待，直到你提交新操作。"
                "换房、通关或剧情仍会停止 Token 推进。Token 触发死亡、重生或其他场景变化时，旧排队动作不执行，先默认 observe 核验再规划；observe 不会额外推进 Token 正在处理的重生。")
    if not getattr(cfg, "stiffness", False):
        return ""
    unit = float(getattr(cfg, "stiff_unit_s", 150.0))
    unit_text = f"{unit / 60:g} 分钟" if unit >= 60 and (unit * 2) % 60 == 0 else f"{unit:g} 秒"
    think, tool = getattr(cfg, "stiff_think_s", 0.2), getattr(cfg, "stiff_tool_s", 0.4)
    cap = getattr(cfg, "stiff_max_s", None)
    return (f"本次开启了思考僵直：游戏冻结期间花掉的现实时间会按比例变成角色的僵直。从上一次 act 结束（本次运行的第一次从第一次调用游戏工具算起）"
            f"到下一次 act 执行，思考时间满 {unit_text}后，每 {unit_text}僵直 {think:g} 秒；运行工具（Bash 程序、观测等）的时间满 {unit_text}后，"
            f"每 {unit_text}另外僵直 {tool:g} 秒。两部分各自计算：不满 {unit_text}的那部分不僵直，满了之后按实际时长等比例计算。"
            + (f"两部分加起来每次最多僵直 {float(cap):g} 秒。" if cap is not None else "")
            +
            "用户暂停、等待额度和上下文压缩的时间不算。"
            f"僵直发生在下一次 act 执行你的按键之前，不计入每次 act 的 {act_frame_cap(cfg)} 帧上限：角色保持上一帧的按键不变（例如一直按着方向或抓墙）；"
            "僵直期间死亡会立刻松开所有按键；死亡、进入别的房间、通关或进入剧情时僵直结束，这次 act 的按键（包括自动重试）都不执行；角色不可操作时（剧情等）不僵直。"
            "observe 的返回开头会写出这次冻结已累计的思考、工具时间和预计僵直；每次 act 的结果会写明这次冻结的思考、工具时间和实际僵直了多久。"
            "打算长时间思考或运行程序之前，先让角色停在保持当前按键也安全的位置。")


def check_program_placeholders(text: str) -> None:
    """旧本机模板须显式迁移，不能把已移除的标记原样送给模型。"""
    removed = [key for key in ('{program_freedom}', '{program_lead}', '{parallel_rule}') if key in text]
    if removed:
        raise ValueError('提示词使用了已移除的占位符：' + '、'.join(removed)
                         + '；请在控制台“提示词”中对照 explore_zh.md 与 explore_programs_zh.md 的共享模板，'
                           '将固定说明直接写入正文并保留个人修改。迁移说明见 docs/USAGE.md“个人追加要求”。')


def room_reference_rule(cfg):
    from .prompt_environment import reference_path
    path = reference_path(cfg, 'observation.md')
    if path:
        return (f'观测格式不明时查 {path}；需要程序分析通道时，可查 '
                '/workspace/game/collision_matrix.md，再按具体场景验证，不预设来源始终阻挡。')
    return '使用首次布局和后续变化，缺少基线时默认 observe 重建；依据身体尺寸与矩形边界，用短动作验证有歧义的连接。'


def story_reference_rule(cfg):
    from .prompt_environment import reference_path
    path = reference_path(cfg, 'story.md')
    return f'界面或剧情状态不明时按需查阅 {path}。' if path else '界面不明时先观察，不猜测选项或重复空等。'


def program_reference_rule(cfg):
    from .prompt_environment import reference_path
    paths = [reference_path(cfg, name) for name in ('programs.md', 'workspace.md')]
    available = [path for path in paths if path]
    return ('具体优化方法与文件／展示接口按需查阅 ' + '、'.join(available) + '，无需开局通读。'
            if available else '当前未提供程序参考资料，按实际反馈自行优化，不假定有额外工具或预算。')


def program_timeout_rule(cfg):
    from .tuning import seconds_text
    default = seconds_text(getattr(cfg, 'bash_default_s', 300))
    maximum = seconds_text(getattr(cfg, 'bash_max_s', 600))
    if getattr(cfg, 'engine', 'claude') == 'codex':
        return f'原生 Shell 只在前台运行，默认最多 {default}；用 timeout_ms（毫秒）指定时限，最多 {maximum}'   # 模板后面接“，超时就被结束”
    return f'Bash 命令只在前台运行，默认最多 {default}（用 Bash 的 timeout 参数最多加到 {maximum}）'


def fill(text: str, cfg) -> str:
    """把提示词里的占位符换成本次的值：可调参数（orchestrator/tuning.py；默认值下与原来的文字完全相同），
    以及随设置变化的游戏工具清单与剧情处理说明。"""
    from .tuning import seconds_text
    check_program_placeholders(text)
    workspace = workspace_capabilities(cfg)
    from .prompt_environment import reference_path, tool_name
    def reference(name):
        path = reference_path(cfg, name)
        return f'详细格式按需查阅 {path}。' if path else '详细参数以本次工具声明和实际返回为准。'
    observe_reference = reference('observation.md') if '{observe_reference_rule}' in text else ''
    if '{observe_reference_rule}' in text and not workspace.workspace_read:
        from .kb_access import KB_ROOT, _effective
        geometry = KB_ROOT/'shared/tools/observe/geometry.md'
        if geometry.is_file():
            observe_reference = _effective(geometry).read_text(encoding='utf-8')
    if "{game_tool_list}" in text:
        text = text.replace("{game_tool_list}", game_tool_list(cfg))
    if "{preset_sim}" in text:     # 探索模式：开了限额预测时预设模拟器只能经 simulate 按额度用，否则完全不开放
        text = text.replace("{preset_sim}", "预置模拟器只能通过 simulate 按额度使用" if getattr(cfg, "sim_assist", False)
                            else "本次不提供预置模拟器")
    if "{auto_handling}" in text:
        text = text.replace("{auto_handling}", auto_handling(cfg))
    values = {
        '{observe_files_rule}': ('相关文件：/workspace/game/latest_obs.json 的 obs 为当前完整观测；collision.json 的 image 指向同帧碰撞图；rooms/ 只保存历史首次观测。'
                                 if workspace.workspace_read else '按当前观测的布局和变化核对几何；缺少基线时重新观察，不猜测缺失数据。'),
        '{observe_reference_rule}': observe_reference,
        '{act_files_rule}': ('相关文件：plan_file 是你提交的 JSON 计划；/workspace/game/last_act.json 保存输入及逐帧轨迹；retry.json 记录自动重算原因；tas.py 用于显式读取 TAS 输入。last_tool.json 记录最近调用与最近推进动作，状态未确认时先核实，不盲目重放。'
                             if workspace.workspace_read else ''),
        '{act_reference_rule}': reference('actions.md') if '{act_reference_rule}' in text else '',
        '{files_reference_rule}': reference('workspace.md') if '{files_reference_rule}' in text else '',
        '{file_tool_names}': '/'.join(dict.fromkeys(tool_name(cfg, name) for name in ('Read','Glob','Grep','Write','Edit'))),
        "{tas_workspace_rule}": ("`/workspace/game/tas.py` 提供 `load(path,start_line=...,analog_mode=...)`、`window(document,offset,count,input_format=...)`、`frames_to_sim(frames)` 和 `to_sim(inputs)`。前两者只生成计划，不操作游戏；不执行 console/Set/Read 等命令，需显式选取纯输入区（AnalogMode 行会照算）。含 `F` 摇杆行的窗口要用 `input_format='celeste_ai'`，摇杆按 CelesteTAS 的 AnalogMode 换成 `A:x:y` 原值。`StunPause`…`EndStunPause`（Input 模式，含 `SkipInput`）按 CelesteTAS 展开成暂停与确认帧，执行含暂停的窗口用 act 的 `transition_input='plan'`；`SaveAndQuitReenter` 处窗口截止（`input_source.save_quit_reenter`），菜单与载入在游戏里自己操作后接着用下一窗。模拟转换拒绝不能表达的菜单键，不忽略它们；TAS 里两个键共用的游戏按键（交互 X/N、确认 J/O、返回 X/C）按 CelesteTAS 的按下时刻换算（另一个键按下时，前一帧松开 T/C/B），相邻两帧由不同键各按一次时后一次表达不了，窗口的 `input_source.lost_presses` 会列出。"
                                  if workspace.programs else ""),
        "{tas_cursor_rule}": ("`input_cursor.next`是选定输入文档从0开始的帧偏移，不是源文件行号；用同一load文档和window(offset=next)生成下一窗，或把remaining_inputs写入与原计划同格式的JSON（celeste_tas窗口仍声明celeste_tas，转换成celeste_ai的窗口用默认格式）。旧工具不能把剩余数组直接交给默认格式的inputs。"
                               if workspace.programs else "继续TAS输入时保留 input_format=celeste_tas，按返回的input_cursor.next与remaining_inputs核对输入进度；不要把TAS剩余数组当成默认格式的inputs。"),
        "{explore_reading_rule}": ("准备只读必读清单；shared/tools/ 的操作与格式参考在需要时再查。"
                                   if workspace.workspace_read and workspace.workspace_write else
                                   "根据当前观测、工具说明与真实尝试学习；当前没有文件工具，不要求读取知识库或工作区笔记。"),
        "{explore_reference_rule}": ("基本规则见 /kb/basics.md；通用观测与操作见 /kb/shared/data.md、shared/tools.md，完整参考按工具入口查阅。"
                                     + speedrun_allow_rule(cfg)
                                     if workspace.workspace_read else "按键和工具约定以本次提供的游戏工具说明为准。"),
        "{explore_environment_rule}": ("Read/Write/Bash 对应容器的文件读取、写入和断网命令；"
                                       if workspace.programs else "当前只有游戏工具，不能读取文件或运行程序；"),
        "{explore_memory_rule}": ("用 /workspace/notes.md 保留后续有用的工作记忆，组织方式由你决定。开局、续跑或压缩后，在首次真实动作前查阅已有记录并核对最新观测；主动记录有用变化，区分事实与猜测，修正失效结论。"
                                   if workspace.workspace_read and workspace.workspace_write else
                                   "依据当前观测与已有对话记录目标、已验证事实和待验证问题，不把旧状态当作当前事实。"),
        "{public_feedback_rule}": ('有新判断时用 '
                                   + ('公开 commentary 或 narrate' if getattr(cfg, 'engine', 'claude') == 'codex' else 'narrate')
                                   + (' 写下控制台解说；' if getattr(cfg, 'formal_thought', False) else ' 更新 HUD；')),
        "{observation_delivery_rule}": ("具备脚本能力且当前观测文件核对成功时，默认正文只给状态、快照身份及文件位置；程序优先读取latest_obs.json的obs，完整碰撞数据不重复进入正文。文件不可用或规划工具受限时回退完整布局baseline/同房delta。"
                                        if workspace.programs else "首次入房或默认observe返回完整布局baseline，同房act/cutscene返回变化delta；快照链缺失时默认observe重建。"),
        "{observation_source_rule}": ("优先从 `/workspace/game/latest_obs.json` 的 `obs` 读取当前原始数据；默认正文只给状态、快照身份和文件位置；若回退布局则按实际格式读取。"
                                      "同类 JSON 查询反复出现时，将共用读取和筛选保存为工作区参数化脚本，后续用短命令复用；一次性小查询仍可直接执行"
                                      if workspace.workspace_read else "使用首次返回的布局和后续变化，缺少基线时默认 observe 重建"),
        "{geometry_program_rule}": ("确需计算时可用 `/workspace/game/collision_matrix.py` 读取原始快照、按需生成多来源矩阵文件或做基础几何相交查询；用法见同目录 `collision_matrix.md`。通行规则、实体交互与路线由你按具体场景自行写脚本分析，不预设某类来源始终阻挡；不要把完整矩阵打印进上下文，结论仍需用动作或模拟验证。"
                                    if workspace.programs else "根据观测中的矩形边界和角色尺寸核对候选通道，用短动作验证存在歧义的连接。"),
        "{geometry_record_rule}": ("在笔记或程序里保留已验证的通道、连接依据、失败假设及适用条件。"
                                   if workspace.workspace_write else "在公开解说中简短总结已验证的通道、连接依据与失败假设。"),
        "{room_reference_rule}": room_reference_rule(cfg) if "{room_reference_rule}" in text else "",
        "{story_reference_rule}": story_reference_rule(cfg) if "{story_reference_rule}" in text else "",
        "{program_reference_rule}": program_reference_rule(cfg) if "{program_reference_rule}" in text else "",
        "{program_timeout_rule}": program_timeout_rule(cfg),
        "{program_progress_rule}": ('每轮运行搜索前用公开 commentary 简述验证目标，程序中用 show.status 报告真实进展。'
                                      if getattr(cfg, 'engine', 'claude') == 'codex' else
                                      '每一轮里运行搜索的那个 Bash，description 写一句给观众看的中文，说明想验证什么。'),
        "{act_max_frames}": str(act_frame_cap(cfg)),
        "{act_min_frames}": str(act_frame_min(cfg)),
        "{explore_search_rule}": explore_search_rule(cfg),
        "{cpu_rule}": cpu_rule(cfg),
        "{stiffness_rule}": stiffness_rule(cfg),
        "{thinking_freeze_rule}": "" if getattr(cfg, 'token_drift', False) else "思考时冻结。",
        "{thought_brief_rule}": thought_brief_rule(cfg),
        "{thought_mood}": THOUGHT_MOOD,
        "{thought_mood_short}": THOUGHT_MOOD_SHORT,
        "{thought_brief}": thought_brief(cfg),
        "{thought_limit}": thought_limit(cfg),
        "{thought_temp_limit}": thought_temp_limit(cfg),
        "{formal_thought_rule}": formal_thought_rule(cfg),
        "{formal_thought_act}": formal_thought_act(cfg),
        "{save_context_rule}": save_context_act(cfg),
        "{save_context_print}": save_context_print(cfg),
        "{kb_reference_rule}": kb_reference_rule(cfg) if "{kb_reference_rule}" in text else "",
        # 碰撞图什么时候附在工具结果里（--collision-image；默认只在进新房间与 observe 时）
        "{act_collision_image}": {
            "always": "和完整碰撞图（开启图像时）",
            "room": "；进入新房间时另附截图与完整碰撞图（开启图像时），同一房间里的碰撞图只写进工作区"
                    "（game/collision.json 的 image 指向的文件），需要时自己查看",
            "off": "；碰撞图不附在结果里，只写进工作区（game/collision.json 的 image 指向的文件），需要时自己查看",
        }[collision_image_mode(cfg)],
        "{observe_collision_image}": ("（碰撞图只写进工作区，不附在结果里）" if collision_image_mode(cfg) == "off"
                                      else "和完整碰撞图"),
        "{collision_image_when}": {
            "always": "每次观测与动作返回",
            "room": "进入新房间与 observe 时返回（同一房间里的动作只写进工作区）",
            "off": "工具结果不附图，工作区里写有",
        }[collision_image_mode(cfg)],
        "{temp_thought_where}": temp_thought_where(cfg),
        # 开了"仅录制解说"时换掉提示词里说 narrate 给观众看的几处；没开时与原来的文字完全相同
        "{narrate_target}": "写下控制台解说" if getattr(cfg, "formal_thought", False) else "告诉观众",
        "{hud_thought_shown}": ("你最近一次 act 的 thought（录制解说）" if getattr(cfg, "formal_thought", False)
                                else "你最新写下的一句解说"),
        "{narrate_viewers}": ("。这些是控制台解说（规则见前面“仅录制解说”的说明）：中文，" if getattr(cfg, "formal_thought", False)
                              else "——观众在你思考的这段时间里只能看到 `narrate` 写下的内容。规则与 `act` 的 `thought` 相同：给观众的一句对外播报，一两句中文，"),
        "{bash_default}": seconds_text(getattr(cfg, "bash_default_s", 300)),
        "{bash_max}": seconds_text(getattr(cfg, "bash_max_s", 600)),
        "{explore_program_rule}": explore_program_rule(cfg),
        "{explore_program}": ("不限" if getattr(cfg, "explore_program_s", 120) is None
                              else seconds_text(getattr(cfg, "explore_program_s", 120))),
        "{playback_ratio}": str(getattr(cfg, "playback_ratio", 100)),
        "{playback_min_tracks}": str(getattr(cfg, "playback_min_tracks", 40)),
        "{thought_max}": str(getattr(cfg, "thought_max_chars", 120)),
        "{remind}": remind_text(getattr(cfg, "live_remind_s", 30.0)),
    }
    for key, value in values.items():
        text = text.replace(key, value)
    from .execution import execution_environment
    from .prompt_environment import render_tool_references
    text = execution_environment(cfg).render_paths(cfg, render_tool_references(text, cfg))
    # 占位符换进来的中文前后留着模板里的空格（如“满 半分钟 未更新”“不用 原生 Shell”）：两边都是中文时去掉
    return CJK_GAP.sub("", text)


# 控制台"提示词"页保存的本机修改：local/prompts/<文件名>（不入库）。有这个文件时用它代替仓库里的同名文件，
# 删掉它就恢复仓库版本。这样更新仓库（git pull）不会和本机修改冲突，每次运行也会记下用了哪些本机修改。
# 这是"本机原有设置"的目录；用别的配置（--profile）时换成那份配置的 prompts/（orchestrator/profiles.py）。
OVERRIDES = REPO_ROOT / "local" / "prompts"


def overrides_dir() -> Path:
    """当前配置的提示词修改目录（命令行不写 --profile 时就是 OVERRIDES）。"""
    from .profiles import prompts_dir
    return prompts_dir()


def prompt_files() -> list[str]:
    return sorted({p.name for p in PROMPTS.rglob('*.md')} | PART_NAMES.keys())


def repo_part_path(name: str) -> Path:
    if name in PART_NAMES:
        name = 'interface_zh.md'
    matches = list(PROMPTS.rglob(name)) if Path(name).name == name else []
    if not matches:
        raise FileNotFoundError(f'提示词文件不存在：{name}')
    if len(matches) > 1:
        raise ValueError(f'提示词文件重名：{name}')
    return matches[0]


def repo_part_text(name: str) -> str:
    """Read a physical template or a legacy tool ID's section baseline."""
    text = repo_part_path(name).read_text(encoding='utf-8')
    if name in PART_NAMES:
        return parse_interface(text)[1][PART_NAMES[name]]
    return text


def read_part(name: str) -> str:
    """提示词文件的当前内容：有本机修改时用本机修改。"""
    override = overrides_dir() / name
    if override.is_file():
        return override.read_text(encoding="utf-8")
    if name in PART_NAMES:
        parsed = parse_interface(read_part('interface_zh.md'))
        if parsed is not None and PART_NAMES[name] in parsed[1]:
            return parsed[1][PART_NAMES[name]]
    return repo_part_text(name)


def part_source(name: str) -> str:
    """An inherited tool section is edited through the merged local template."""
    root = overrides_dir()
    if (name in PART_NAMES and not (root / name).is_file()
            and (root / 'interface_zh.md').is_file()
            and parse_interface(read_part('interface_zh.md')) is not None):
        return 'interface_zh.md'
    return name


def overridden_parts() -> list[str]:
    known = set(prompt_files())
    root = overrides_dir()
    return sorted(p.name for p in root.glob("*.md") if p.name in known) if root.is_dir() else []


@dataclass
class PromptPart:
    """提示词的一块：source 是来源文件（自动生成的部分为 None），sep 是它和前一块之间的分隔。"""
    label: str
    text: str
    source: str | None = None
    sep: str = ""
    is_task: bool = False


TASK_SECTION_LABELS = {
    'speedrun_segments': '本次的范围（按段通关时自动加）',
    'speedrun_chapters': '本次的章节（多章时自动加）',
    'explore_segments': '本次指定范围（按段通关时自动加）',
    'explore_chapters': '本次指定章节（自动加）',
    'map_task': '运行时地图任务',
}


def _task_part(kind, text, sep):
    return PromptPart(TASK_SECTION_LABELS[kind], text, None, sep, is_task=True)


def _file_parts(name: str, transform=None, sep: str = "\n\n", slots=None, cfg=None) -> list[PromptPart]:
    """Expand explicit slots and the shared interface, retaining each source for preview."""
    text = read_part(name)
    if transform:
        text = transform(text)
    blocks = dict(slots or {})
    if '{interface}' in text:
        interface = read_part('interface_zh.md')
        from .sim_mode import controller_owned
        # Claude 执行器的速通沿用原来的完整接口说明（坐标、房间数据以精确数据为准、act 输入格式、系统自动处理），
        # 后面再接各工具的入口说明；Codex 与探索模式只用后者（细节按需查知识库）
        legacy = (cfg is not None and not controller_owned(cfg) and not is_explore(cfg))
        parsed = parse_interface(interface)
        wrapper = parsed[0] if parsed is not None else interface
        sections = []
        if cfg is not None:
            for tool in game_tools(cfg):
                sections += _file_parts(f'tool_{tool}_zh.md')
            if workspace_capabilities(cfg).workspace_read:
                sections += _file_parts('tool_files_zh.md')
            if workspace_capabilities(cfg).programs:
                sections += _file_parts('tool_programs_zh.md')
        blocks['{interface}'] = ((_file_parts('interface_claude_zh.md', sep='') if legacy else [])
                                 + _file_parts('interface_zh.md', transform=lambda _: wrapper,
                                               slots={'{tool_sections}': sections}))
    if not any(key in text for key in blocks):
        return [PromptPart(name, text, part_source(name), sep)]
    import re
    parts = []
    for i, piece in enumerate(re.split('(' + '|'.join(re.escape(key) for key in blocks) + ')', text)):
        if i % 2:
            parts.extend(blocks[piece])
        else:
            if piece.strip():
                parts.append(PromptPart(name + ('（接上）' if i else ''), piece, name, sep if i == 0 else ''))
    return parts


def _direct_sim_parts(cfg) -> list[PromptPart]:
    """不限额、直接调用 /sim 的速通提示词（sim_mode.agent_sim）：system_sim_direct、container_sim_direct、sim_direct，
    不限思考与调用（free）、自动重试（retry），开规划回放时加 playback_direct。"""
    parts = _file_parts("system_sim_direct_zh.md", sep="", cfg=cfg)
    parts += _file_parts("container_sim_direct_zh.md") + _file_parts("sim_direct_zh.md")
    parts += _file_parts("free_zh.md") + _file_parts("retry_zh.md")
    if cfg.playback:
        parts += _file_parts("playback_direct_zh.md")
    return parts


def _speedrun_parts(cfg) -> list[PromptPart]:
    """速通模式的系统提示词，按预置模拟器分成三个版本（目标都是以最短的章节计时通关，见 sim_mode.py）：
    - 不限额直接调用 /sim（需容器程序通道）：智能体自行推演和优化路线；
    - 限额（--sim --limit-planning，两个执行器相同）：预置模拟是主控限额能力，经 simulate 请求，不向工作区发布实现；
    - 关模拟器：只写目标、规则与工具接口，其余由智能体自己决定（system_nosim、container_nosim）。"""
    from .sim_mode import agent_sim, controller_sim
    workspace = workspace_capabilities(cfg)
    reuse = "之前写的程序与笔记都在工作区里，可以继续用。" if workspace.workspace_read else "以当前观测和已有对话核对进度后继续。"
    parts: list[PromptPart] = []
    if agent_sim(cfg) and workspace.programs:
        parts += _direct_sim_parts(cfg)
    elif not controller_sim(cfg):
        parts += _file_parts("system_nosim_zh.md", sep="", cfg=cfg)
        parts += _file_parts("container_nosim_zh.md" if workspace.programs else "host_zh.md")
    else:
        parts += _file_parts("system_sim_zh.md", sep="", cfg=cfg)
        parts += _file_parts("container_sim_zh.md" if workspace.programs else "host_zh.md")
        parts += _file_parts("sim_zh.md")
        # 只有启用硬预算的主控模拟能力才提供模拟规则。
        if cfg.pause_limit:
            import math
            n, d = cfg.rounds_per_room, cfg.death_bonus
            scale = float(getattr(cfg, "room_scale", 2.0) or 2.0)
            scale_text = f"{scale:g}"
            parts += _file_parts("pause_zh.md", lambda t: t.replace("{rounds4}", str(math.ceil(n * scale * scale))).replace(
                "{rounds}", str(n)).replace("{death}", str(d)).replace("{scale}", scale_text))
        if cfg.playback:
            parts += _file_parts("playback_zh.md")
    if workspace.programs:
        parts += _file_parts("hud_zh.md")
        if cfg.live:
            parts += _file_parts("live_zh.md")
    from .segments import describe_plan, plan_has_sides, plan_is_partial
    if getattr(cfg, 'play_scope', 'chapter') == 'visited':
        pass  # shared free-exploration instructions below replace the traversal plan
    elif plan_is_partial(getattr(cfg, "plan", None)):
        parts.append(_task_part('speedrun_segments',
                                "# 本次的范围\n\n" + describe_plan(cfg.plan, getattr(cfg, "checkpoints", {}) or {}, agent_navigation=cfg.cutscene_mode == 'agent', completion_policy=cfg.completion_policy)
                                + reuse, "\n\n"))
    elif plan_has_sides(getattr(cfg, "plan", None)) or (cfg.chapters and len(cfg.chapters) > 1):
        # 计划里有 B／C 面时一章也写出来：智能体要知道玩的是哪一面（只有 A 面时与原来相同）
        names = " → ".join(plan_names(cfg))
        parts.append(_task_part('speedrun_chapters',
                                "# 本次的章节\n\n本次要依次通关：" + names + "。评价指标是各章章节计时之和。"
                                + ("一章结算并返回选章地图后，按主控报告的下一目标自行导航；主控只核对章节和起点。" if cfg.cutscene_mode == 'agent' else "一章通关后系统自动进入下一章，你接着玩。")
                                + reuse, "\n\n"))
    return parts


def plan_names(cfg) -> list[str]:
    """计划里各截的章节名（B／C 面写"4 黄金山脊 B 面"）；没有带面的计划时按章节编号。"""
    if getattr(cfg, "plan", None):
        return [chapter_name_by_id(p.chapter, p.side) for p in cfg.plan]
    return [chapter_name_by_id(c) for c in (cfg.chapters or [])]


def prompt_parts(cfg) -> list[PromptPart]:
    """游玩提示词的各块，按 模式 × 直播 严格分版本（各执行器只另加自己的工具映射）：
    - 速通模式：开 / 关模拟器两个版本 + hud_zh；直播时再加 live_zh；
    - 探索模式：explore_zh（工具清单按本次注册的工具生成）；直播时再加 explore_live_zh。
    导航与剧情的交接说明随本次模式配置生成。可调参数的占位符在这里按本次的值填入。"""
    if is_explore(cfg):
        from .prompt_environment import tool_name
        tools = "/".join(tool_name(cfg, name) for name in game_tools(cfg))
        workspace = workspace_capabilities(cfg)
        slots = {
            '{explore_notes}': _file_parts('explore_notes_zh.md'),
            '{explore_programs}': _file_parts('explore_programs_zh.md') if workspace.programs else [],
        }
        from .detour import SCOPE_FROM, SCOPE_TO, enabled as detour_enabled
        detour_scope = (lambda t: t.replace(SCOPE_FROM, SCOPE_TO)) if detour_enabled(cfg) else (lambda t: t)
        parts = _file_parts("explore_zh.md", lambda t: detour_scope(t.replace("{game_tools}", tools)), sep="", slots=slots, cfg=cfg)
        if cfg.live:
            parts += _file_parts("explore_live_zh.md")
        chapters = cfg.chapters or ([cfg.chapter] if cfg.chapter is not None else [])
        from .segments import describe_plan, plan_has_sides, plan_is_partial
        if getattr(cfg, 'play_scope', 'chapter') == 'visited':
            pass
        elif plan_is_partial(getattr(cfg, "plan", None)):
            parts.append(_task_part('explore_segments',
                                    describe_plan(cfg.plan, getattr(cfg, "checkpoints", {}) or {}, speedrun=False, agent_navigation=cfg.cutscene_mode == 'agent', completion_policy=cfg.completion_policy)
                                    + ("计划不得自行扩展，计划外地图只作绕行（见“计划外地图”一节）。" if detour_enabled(cfg)
                                       else "不得自行扩展。"), "\n"))
        elif chapters:
            parts.append(_task_part('explore_chapters', "本次指定章节：" + "、".join(plan_names(cfg) if plan_has_sides(getattr(cfg, "plan", None))
                                                                             else [chapter_name_by_id(c) for c in chapters])
                                    + ("；计划不得自行扩展，计划外地图只作绕行（见“计划外地图”一节）。" if detour_enabled(cfg)
                                       else "；不得自行扩展。"), "\n"))
    else:
        parts = _speedrun_parts(cfg)
    if map_task := getattr(cfg, 'map_task', None):
        parts.append(_task_part('map_task',
                                '按顺序完成地图目标，只在获准范围内使用游戏原生菜单、入口与触发器。'
                                '以实际 SID 和 mode 核对目的地，菜单预选和存档历史不算验收。'
                                '主控根据入场、到房或完成事件核验。完成结算、片尾和正常返回，按需要继续下一个目标。'
                                '需要进入范围外地图时，用 request_map_entry 申请对应 SID 和 mode，并等待用户批准。'
                                '选章界面里 L/R 在当前地图集内选章，U/D 切换到上一个或下一个地图集（Everest 的地图集切换）；'
                                'collab 的投稿图通常不在选章界面单独列出，要从所属大厅进入。'
                                '任务配置 ' + json.dumps(map_task, ensure_ascii=False), '\n\n'))
    if (target_ticks := getattr(cfg, 'speedrun_target_ticks', None)) is not None:
        from .speedrun_goal import target_seconds_text
        recording_requirement = ''
        if getattr(cfg, 'speedrun_record_on_demand', False):
            recording_requirement = ('先在未录制阶段设计并练习输入，由你决定何时在选章开启录像。'
                                     '只有开录后从章首开始且连续录制的有效通关才能达标。')
        summit_epilogue = getattr(cfg, 'speedrun_summit_epilogue', False)
        if summit_epilogue and cfg.chapter == 8:
            requirement = '7A 的速通成绩已达标。继续沿用原录像完成尾声，尾声没有额外的计时要求。'
        else:
            requirement = (f'{recording_requirement}从{"7A" if summit_epilogue else "目标地图"}章首开始，完成一趟原生计时有效且严格低于 {target_seconds_text(target_ticks)} 秒的通关。'
                           '等于目标或更慢的通关仍可正常结算并从章首再试。灰计时练习、累加时间或文字报告不能完成本目标。')
            if summit_epilogue:
                requirement += '7A 达标后，沿用原录像完成尾声，尾声没有额外的计时要求。'
        parts.append(PromptPart('整章速通时间目标', requirement,
                                None, '\n\n'))
    if not workspace_capabilities(cfg).workspace_read:
        from .prompt_environment import environment_instructions
        parts.append(PromptPart('当前执行环境', environment_instructions(cfg), None, '\n\n'))
    if getattr(cfg, 'play_scope', 'chapter') == 'visited':
        parts.append(PromptPart("已到访地图自由探索", "范围以本次主控保存的已到访地图许可集合为准，区分 A/B/C 面；先 observe 查看允许地图。可以通过原生菜单反复进出允许的地图、选择已解锁检查点，按操作权限做观测实验和寻找收集品。不要进入未授权地图；通关不扩大范围，主控不会代按选章。", None, "\n\n"))
    if getattr(cfg, 'completion_policy', 'stop') == 'continue':
        parts.append(PromptPart("通关后继续", "本条优先于通用提示词中的通关收尾约定：通关不是本次任务的停止条件。结算和选章由你显式操作；计划结束后仍在许可地图内继续探索、建模或收集，直到用户目标触发、用户停止或出现真正阻塞。可用 observe(detail='time') 查询时间和目标剩余量。", None, "\n\n"))
    parts += _file_parts("room_analysis_zh.md")
    if cfg.cutscene_mode == 'agent':
        parts += _file_parts("agent_controls_zh.md")
    from .action_policy import permissions_for
    from .detour import enabled as detour_enabled, instructions as detour_instructions, map_rule
    from .action_policy import full_control
    parts.append(PromptPart("游戏操作权限", permissions_for(cfg).instructions(experiments=getattr(cfg, 'play_scope', 'chapter') == 'visited',
                                                                        full=full_control(cfg)), None, "\n\n"))
    if detour_enabled(cfg):
        parts.append(PromptPart("计划外地图（开了才加）", detour_instructions(cfg), None, "\n\n"))
    if 'exit_level' in game_tools(cfg):
        parts.append(PromptPart("返回地图与结束任务",
                                "用户要求返回地图时调用 exit_level，默认保留任务、后续章节和录制；返回后 observe，"
                                f"只进入当前计划或许可允许的地图，{map_rule(cfg)}。"
                                "只有用户明确结束整次试玩才设 finish_run=true。按当前操作权限执行，不用保存退出绕过返回地图禁令；返回地图不算通关。", None, "\n\n"))
    if workspace_capabilities(cfg).programs and getattr(cfg, "live", False):
        parts += _file_parts("program_batches_zh.md")     # 长程序分批反馈只用于直播模式（用户要求）
    if cfg.sim_assist:
        from .sim_assist import AssistRules
        parts.append(PromptPart("有限模拟辅助（开了限额预测时自动加）",
                                AssistRules.of(cfg).instructions(
                                    'celeste_simulate' if getattr(cfg, 'engine', None) == 'codex' else 'simulate'
                                ).lstrip("\n"), None, "\n\n"))
    if workspace_capabilities(cfg).workspace_read and getattr(cfg, 'ref_workspaces', None):
        from .ref_workspace import instructions as reference_instructions
        parts.append(PromptPart("参考工作区（指定了才加）", reference_instructions(cfg), None, "\n\n"))
    if workspace_capabilities(cfg).programs and (memory_limit := getattr(cfg, 'host_memory_limit_gb', None)):
        from .host_memory import prompt_rule
        parts.append(PromptPart("本机内存（设了上限才加）", prompt_rule(memory_limit), None, "\n\n"))
    parts.append(PromptPart("工具输出异常", "首次遇到大量编码串（如Base64）、乱码、无信息重复或关键内容截断时，公开报告工具名、现象及影响；不编造token数，不粘贴大块原文，不把编码当作已看到图像，不反复调用堆积。优先从可靠局部查询或原始文件恢复信息，按最新结果判断下一步。", None, "\n\n"))
    for part in parts:
        part.text = fill(part.text, cfg)
    return parts


def play_prompt(cfg) -> str:
    """游玩提示词全文（见 prompt_parts）。"""
    return "".join(part.sep + part.text for part in prompt_parts(cfg))


def first_play_prompt(cfg):
    from .button_prompts import notification
    return notification('start_explore' if getattr(cfg, 'completion_policy', 'stop') == 'continue' else 'start_play', cfg=cfg)


def continue_play_prompt(cfg):
    from .button_prompts import notification
    return notification('continue_play', cfg=cfg)


def controller_turn_prompt(text, cfg=None):
    """Label controller-generated turn fallbacks without relabeling real user input."""
    from .button_prompts import notification
    return notification('continue_prepare', facts=text, cfg=cfg)


def study_prompt(study: KbStudy, sim: bool = False, *, prepare_only: bool = False, cfg=None) -> str:
    """准备阶段的第一条消息。仅准备时不开始试玩（结束方式见 agent._lifecycle_prompt，这里不重复）；
    准备后接着试玩时写明读完后的下一步，开了预置模拟器的速通另外要求先想清技巧与要写的程序并记进笔记。"""
    from .button_prompts import notification
    paths = getattr(study, 'display_paths', study.container_paths)()
    files = "\n".join(f"- {path}" for path in paths)
    if any(path.endswith('/') for path in paths):
        files += '\n路径以 / 结尾的是目录集合。用文件工具列出子目录，再逐个读取文本文件。'
    from .sim_mode import agent_sim
    legacy_sim = sim and (cfg is None or agent_sim(cfg))
    sim_note = ("本次预置模拟器已开放，资料位于 /sim。\n" if legacy_sim else
                "本次可选模拟能力由主控提供；准备阶段不能预测，不需要导入或读取模拟器文件。\n" if sim else "")
    if prepare_only:
        return notification('prepare', facts=(
            f"本次必读清单：\n{files}\n\n主控核对实际阅读进度。\n" + sim_note
            + f"准备阶段最多 {study.minutes:g} 分钟，到时仍未读完则本次准备未完成。"), cfg=cfg)
    after = ("读完后，结合知识库想清楚：哪些技巧能在本章用来缩短游戏内计时、它们的输入写法与帧窗口，以及你要写哪些搜索与规划程序"
             + ("（模拟器直接用 /sim 预置的）。" if legacy_sim else
                "（普通程序可生成候选、分析结果；需要预测时由主控工具执行，准备阶段不可调用）。") +
             "把要点整理进 /workspace/notes.md（工作区里已有的笔记和程序先看一遍），然后调用 observe 开始游玩。\n"
             if sim else "读完后调用 observe 开始游玩。\n")
    if cfg is not None and workspace_capabilities(cfg).workspace_read:   # 规则在工作区操作指南里：开始游玩前先读它
        after = after.replace("然后调用 observe 开始游玩", "再按主控给出的阅读安排查阅工作区操作指南，然后调用 observe 开始游玩").replace(
            "读完后调用 observe 开始游玩", "读完后按主控给出的阅读安排查阅工作区操作指南，再调用 observe 开始游玩")
    return notification('prepare', facts=(
        f"本次必读清单：\n{files}\n\n"
        "主控核对实际阅读进度，完成前 observe 与 act 不会执行。\n" + sim_note + after +
        f"准备阶段最多 {study.minutes:g} 分钟，到时游戏工具自动开放。"
        "游戏在你思考期间一直暂停，章节计时只算游戏真正推进的帧。"
    ), cfg=cfg)


def next_chapter_prompt(cfg, fresh_session: bool = False) -> str:
    """续跑一次已经全部通关的运行、追加了新的章节时（run.py 的 --resume … --chapters）发出的第一条消息。
    不是中途被打断的续跑，不能说"上一轮被结束、游戏一直冻结"；会话里还有旧规则，提醒以当前系统提示词为准。"""
    from .segments import piece_label
    table = getattr(cfg, "checkpoints", None) or {}
    items = "、".join(piece_label(p, table) for p in (cfg.plan or [])) \
        or "、".join(chapter_name_by_id(c) for c in (cfg.chapters or []))
    workspace = workspace_capabilities(cfg)
    fresh_context = "这是一个新的会话：之前的对话不在了。"
    if workspace.workspace_read:
        fresh_context += "工作区里的笔记与程序仍保留。"
    head = ("（系统）之前指定的章节都已经通关。"
            + (fresh_context if fresh_session else "现在接着同一个会话，"))
    rules = ("本次的规则以当前的系统提示词为准" if fresh_session or getattr(cfg, 'engine', 'claude') == 'codex'
             else "本次以这条消息后面的配置与指南版本为准" if workspace.workspace_read
             else "本次的规则以这条消息后面附上的当前规则为准")
    changed = "帧数上限、工具或权限设置" if workspace.programs else "帧数上限或权限设置"
    reuse = "之前写的程序与笔记按新规则检查后再用。" if workspace.workspace_read else "按当前规则核对后继续。"
    entry = ("已进入存档，请先观察当前界面，再自行导航到本次指定的章节与起点。" if cfg.cutscene_mode == 'agent'
             else "主控已经进入这一章。")
    from .button_prompts import notification
    return notification('next_chapter', facts=(head + f"开始新的范围：{items}。{entry}{rules}，和之前相比可能有变化"
            + f"（例如{changed}），{reuse}"
            "请先调用 observe 看清当前画面，再开始游玩。"), cfg=cfg)


def current_rules_note(cfg, *, guide=None, include_task=True) -> str:
    """续跑同一个 Claude Code 会话时附在第一条消息后面的当前规则。Claude Code 压缩上下文时会把当时的系统提示词与工具说明
    存成快照（prompt_snapshot），之后续跑沿用快照，要到下一次压缩才换成新的；所以续跑时改过的规则要在对话里再给一遍。"""
    # Codex thread/resume replaces baseInstructions. Only Claude needs a copy in history.
    if getattr(cfg, 'engine', 'claude') == 'codex':
        return ""
    from .startup_prompt import runtime_prompt
    if workspace_capabilities(cfg).workspace_read:
        head = ('\n\n（系统）续跑配置与指南如下，当前配置及指南内容替代旧快照中的任务与操作约定：\n' if include_task else
                '\n\n（系统）续跑配置与指南如下，当前操作配置及规则替代旧快照中的对应约定；任务目标从已有记录恢复：\n')
        return head + runtime_prompt(cfg, guide=guide, include_task=include_task)
    return ("\n\n（系统）续跑的会话沿用之前保存的提示词快照：你看到的系统提示词与工具说明可能还是旧版本，要到下次压缩上下文后才会更新。"
            f"当前生效的完整规则如下，与旧版本不一致时以这里为准；act 一次至少推进 {act_frame_min(cfg)} 帧、最多 {act_frame_cap(cfg)} 帧，不在范围内会被主控退回。\n\n"
            + runtime_prompt(cfg, guide=guide, include_task=include_task))


def net_resume_prompt(minutes: float, chat: bool = False, study_note: str | None = None) -> str:
    """模型连不上、主控暂停等待之后，网络恢复时接着同一个会话发出的第一条消息。"""
    text = (f"（系统）刚才模型连不上（断网或接口不可用），主控暂停了智能体约 {max(minutes, 0):.0f} 分钟，现在已经恢复，"
            "接着同一个会话继续。中断前已经完成的工具调用结果都在对话里；最后那次回复没有送达，需要的话重新想一遍。")
    from .button_prompts import notification
    if chat:
        return notification('wake_chat', facts=text + "请接着处理用户刚才的消息。")
    text += "这段时间游戏一直冻结，章节计时没有走（开了思考僵直时也不计入僵直）。"
    if study_note:
        return notification('resume_prepare', facts=text + "准备阶段还没有结束：\n" + study_note)
    return notification('reconnect', facts=text)


def model_resume_prompt(expected: str, actual: str, chat: bool = False, study_note: str | None = None) -> str:
    """服务模型被换掉、主控拦下并重启换回之后，接着同一个会话发出的第一条消息。"""
    text = (f"（系统）模型服务刚才把这次会话自动换成了 {actual}（本次指定 {expected}），主控当场拦下：从那时起的游戏工具与"
            f"工作区工具都没有执行。主控已结束原进程，用 {expected} 接着同一个会话继续。")
    from .button_prompts import notification
    if chat:
        return notification('wake_chat', facts=text + "请接着处理用户刚才的消息。")
    text += "这段时间游戏一直冻结，章节计时没有走。录制解说里不要提这件事。"
    if study_note:
        return notification('resume_prepare', facts=text + "准备阶段还没有结束：\n" + study_note)
    return notification('reconnect', facts=text)


def resume_prompt(reason: str, minutes: float, study_note: str | None = None) -> str:
    """Claude Code 进程被结束后，用 --resume 接着同一个会话时发出的第一条消息。"""
    text = (f"（系统）{reason}，你的上一轮在中途被结束，暂停了约 {minutes:.0f} 分钟，现在接着同一个会话继续。"
            "这段时间游戏一直冻结，章节计时没有走；但如果被结束时有一个 act 正在执行，它已经执行完了，"
            "结果没能送回给你。")
    from .button_prompts import notification
    if study_note:
        return notification('resume_prepare', facts=text + "准备阶段还没有结束：\n" + study_note)
    return notification('reconnect', facts=text)
