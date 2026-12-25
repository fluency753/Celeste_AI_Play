"""游戏工具 MCP 服务：观测、游玩、公开解说、推理强度与按用户要求退出关卡。"""
from __future__ import annotations

import asyncio
import time
import json
from functools import wraps

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from tools.cutscene import story_decision, story_input

from .game_session import ActError, GameSession
from .token_menu import TokenMenuBoundary
from .token_drift import token_observe_notice
from .recording import RecordingHalt
from .telemetry import publish
from .kb_study import KbStudy
from .observation import describe_attempts, describe_obs, describe_step, upscale_png
from .efforts import valid_effort
from .model_catalog import RuntimeModelCatalogError
from .modes import act_frame_cap, act_frame_min, collision_image_mode, game_tools, is_explore
from .prompting import fill
from .collision_view import render_collision_view
from .geometry_context import geometry_page
from .observation_delivery import ObservationDelivery, FILE_JSON_HEADER, ROOM_JSON_HEADER
from .execution import workspace_capabilities, workspace_reference
from .stop_categories import REASON_MAX_CHARS as STOP_REASON_MAX
from .tool_record import RecordedMCPServer, compact_step

ACT_DESCRIPTION = """推进游戏若干帧并返回结果、角色状态{act_collision_image}。{observation_delivery_rule} observe(detail="geometry",region=[x,y,w,h])可按需查看最近缓存的局部精确对象；detail="player"查询完整玩家内部状态。不把当帧阻挡当成永久不可达。{save_context_rule}

inputs：按顺序执行的按键段，每段写作 "帧数,按键"，例如 ["12,R", "1,R,J", "15,R,J", "8,R"]。
input_format：省略为 celeste_ai；显式 celeste_tas 使用 TAS 离散按键 J/K 双跳、X/C 双冲刺、Z/V 双蹲冲、G/H 双抓、S 暂停、Q 重试、N 日志、O 确认，并保留兼用绑定。须 智能体自理模式与桥接1.0.20。TAS执行和观察不自动补帧；不支持的模拟或脚本命令明确报错。
  切换格式前须用原格式显式执行一帧空输入松键，不能靠切换格式制造按下边沿。
  按键：L R U D 方向，J 跳，X 冲刺，Z crouch dash，G 抓墙，T 交互；K、Y、V 是第二个跳、冲刺、crouch dash 键
  （按住 J 时按下 K 也算一次新的"按下"，可以在相邻两帧各跳一次）；A:角度 是推满的左摇杆：角度以度为单位、逆时针（0 右、90 上、180 左、270 下），方向分量为 (cos, sin)，出现时取代 L R U D；A:x:y 直接给出左摇杆值（x 右、y 上为正，各在 -1～1 之间，单精度原样写入，长度不必是 1），用于复现 CelesteTAS 各 AnalogMode 量化后的摇杆；L R U D 是数字输入，斜向时两个分量都是 1。
  C 是确认键，两种模式都可用：画面冻结在等确认的界面（如第一次拿到磁带后的"B 面已解锁"、吃心后的诗句）时按它，主控托管模式下主控会先替你按；速通模式与 智能体自理模式还可用 B 返回、P 暂停、N 日志，直接操作暂停菜单（速通模式下含重试、重启章节、返回地图等；选项与 Mod 选项由主控拦截）、对白与结算。
  只写帧数表示这些帧不按任何键，例如 "5"。一次至少 {act_min_frames} 帧、最多 {act_max_frames} 帧（不足时自己在末尾补空帧或继续保持按键，不在范围内主控会退回；截断条件照样提前停下）。
plan_file：（有工作区时可用）工作区里的计划文件路径，与 inputs 二选一。内容是按键段数组，或对象：
  {"inputs": [...], "expect": [[x, y], [x, y, "Dash"], null, ...], "tolerance": 0.5,
   "stop_on": [...], "retry": {"command": "python3 planner.py", "max": 3, "timeout_s": 20, "on": ["death", "deviate"]}}
  expect 是每帧推进后 Madeline 的预期位置（与轨迹 x、y 同一口径，可附状态名），偏差超过 tolerance 像素就停下（deviate）。
  JSON也可声明input_format，旧会话工具没有同名参数时使用此方式。/workspace/game/tas.py 可把显式选定的TAS输入行切成有来源游标的JSON计划；动作返回input_cursor与remaining_inputs，按实际consumed继续，不自动执行剩余输入。
  retry：死亡、偏离（或 "done"：按键用完仍在本房间）时，主控在零网络沙箱里运行 command（工作目录 /workspace），
  它应读取 /workspace/game/ 下的最新数据并改写同一个计划文件，主控接着执行，最多 max 次，不唤醒你。格式详见 /kb/game_data.md。
thought：给观众的一句中文解说{thought_brief}，会显示给观众。这是对外的一句话，不需要复述你的推理过程；只写结论性的判断（难点在哪、怎么取舍、打算怎么过），
  不写具体数值（帧数、坐标、速度、推演条数等），也不写用了什么算法、程序搜出了什么路线。{thought_mood_short}{formal_thought_act}
stop_on：提前停下的条件，可选 death room uncontrollable controllable land refill complete story_input story_decision；
  默认 ["death", "room", "complete"]，death 总会生效；智能体自理时已登记通关后不再用 complete 反复截断结算操作。
transition_input：失去控制期间的按键。省略或 hold：智能体自理时角色失去控制就停下，换房转场由主控按住出房那一帧的键推进到恢复控制。
  plan：失去控制时不停下（换房转场、暂停菜单与 StunPause、保存并退出后的菜单与重新载入），照常执行这次的按键；按键在转场中途、或换房后的入场与落地动画里用完时直接交回，主控不代按，也不代为推进到可操作，用下一次 act 提供剩余帧的按键（可以在落地动画里按暂停）。
  两种格式都可用；celeste_tas 格式本来就不代按转场，plan 只去掉失去控制时的强制截断。
celeste_ai格式下，{auto_handling}智能体自理模式下主控在剧情可尝试跳过时先交回，可选skip或watch继续观看到实际输入节点或恢复控制。celeste_tas格式下不自动补这些帧，由明确输入推进。读取storyDecision、storyInput与story；inCutscene标记本身不表示角色失控。"""

WORKSPACE_NOTE = "（完整观测：/workspace/game/latest_obs.json；统一碰撞：/workspace/game/collision.json，image指向同一快照的碰撞图；本次逐帧轨迹：/workspace/game/last_act.json；最近游戏工具调用：/workspace/game/last_tool.json）"
SIM_NOTE = WORKSPACE_NOTE[:-1] + "；模拟仅通过主控 simulate 工具请求，工作区不提供模拟器）"
# Claude 执行器开预置模拟器（/sim 挂进容器）时的版本
AGENT_SIM_NOTE = WORKSPACE_NOTE[:-1] + "；当前帧的模拟器起始状态：/workspace/game/sim_state.json）"

OBSERVE_DESCRIPTION = '默认获取新观测{observe_collision_image}，可有界等待已核实的过渡和演出。{observation_delivery_rule}detail="geometry"按region=[x,y,w,h]查询最近观测缓存，offset/limit分页最多64；后续页必须带snapshot_id，观测更新后失效。详情保留完整反射状态与整形状，不裁掉孔洞；detail="player"只查询完整玩家状态；detail="time"按秒查询桥接/章节计时、现实用时及各时长目标已用/剩余时间，游戏帧取缓存，桥接时钟不是本轮任务时长。三种详情均不推进游戏、不改变变化基线，无工作区也可用。来源scope/coverage仍限制覆盖。'

# 整房间精确数据前的标题：房间信息以它为准，截图与字符地图只作参考（字段说明在系统提示词"房间数据"一节）

SET_EFFORT_DESCRIPTION = '调整下一轮推理强度，不推进游戏。level取观测头部可选档位，reason说明原因；简单房间可调低、难房间调高。调用后结束本轮，不再调用工具；主控切换后通知继续。'


NARRATE_DESCRIPTION = "更新 HUD 公开解说，不推进游戏。thought 用一两句中文（{thought_limit}）写一句给观众的对外播报，写结论即可，不需要复述推理过程；不写具体数值、算法或内部推理，技巧专名用英文。{thought_mood_short}一有新的结论就先写一句，不要攒到 act 时才写；换了一个判断时再更新一句结论，不重复空话。"

# 开了"仅录制解说"（--formal-thought）时 narrate 的说明：写的是控制台解说，只显示在控制台，游戏画面的 HUD 上没有
NARRATE_TEMP_DESCRIPTION = '更新控制台解说，{temp_thought_where}。不推进游戏。thought 用中文（{thought_temp_limit}）写一句结论性的判断，不写数值、算法或内部推理，不需要复述推理过程，技巧专名用英文。'

COMPACT_ACT_DESCRIPTION = '''推进输入并返回新状态{act_collision_image}。{save_context_rule}
inputs 为按键段数组，如 ["12,R","1,R,J","27,R"]；与工作区 JSON plan_file 二选一。至少 {act_min_frames}、最多 {act_max_frames} 帧，截断可提前停下。方向 LRUD，J跳/X冲刺/G抓墙/T交互，Z蹲冲，K/Y/V为第二键；纯帧数松键，重复触发须松开1帧。C确认；agent剧情另可B返回/P暂停/N日志。
stop_on 可选 death/room/uncontrollable/controllable/land/refill/complete/story_input/story_decision，默认 death/room/complete；death总生效，触发后剩余输入不执行；agent已登记通关后不因complete反复截断结算。
thought 给观众的一句中文解说{thought_brief}，显示给观众，只写结论性判断，不写数值、算法或内部推理，不需要复述推理过程。{thought_mood_short}{formal_thought_act}
input_format 默认celeste_ai；TAS须显式celeste_tas且agent剧情，TAS不自动推进转场／重生，不能混用键义。复杂计划和TAS使用前查 {actions_reference}；数据格式查 {observation_reference}。'''

COMPACT_OBSERVE_DESCRIPTION = '''获取新观测{observe_collision_image}，可有界等待已核实的过渡和演出。文件可用时返回状态与latest_obs.json位置，否则baseline/delta。detail="geometry"用region=[x,y,w,h]精查缓存，offset/limit分页最多64，后续页带同一snapshot_id；观测更新后重查第一页。detail="player"查完整玩家；detail="time"按秒查章节／现实计时及目标剩余量，桥接累计时钟不等于任务时长。三种详情不改变布局基线。身份、覆盖和形状完整性须核对，未知或局部空结果不证明安全。格式查 {observation_reference}。'''


def observation_tool_description(cfg, name):
    from .sim_mode import agent_sim
    from .prompt_environment import reference_path
    observation = reference_path(cfg, 'observation.md')
    actions = reference_path(cfg, 'actions.md')
    if observation and (name != 'act' or actions):
        text = COMPACT_ACT_DESCRIPTION if name == 'act' else COMPACT_OBSERVE_DESCRIPTION
        text = text.replace('{observation_reference}', observation).replace('{actions_reference}', actions or '')
    else:
        text = ACT_DESCRIPTION if name == 'act' else OBSERVE_DESCRIPTION
    if name == 'act' and not workspace_capabilities(cfg).workspace_read:
        before, after = text.split('plan_file：', 1)
        text = before + 'plan_file 当前无文件能力，不可用。\nthought：' + after.split('thought：', 1)[1]
    elif name == 'observe' and agent_sim(cfg):
        path = workspace_reference(cfg, None, 'game', 'sim_state.json')
        text += f'当前帧可模拟时，起始状态写入 {path}。'
    return text

# 实时展示的解说更新计时器：思考状态累计满 RunConfig.live_remind_s 秒没有 narrate，就在智能体下一次调用任何工具时
# 由容器里的 PreToolUse 钩子把这句提醒放到那次工具结果旁边（见 tool_gate.add_gate_route 与 agent-container/celeste-gate.py）
LIVE_REMINDER = ("（系统·实时展示）你已经思考了约 {s} 秒没有更新 HUD 上的解说，观众那边还没有新的内容。"
                 "请调用 narrate 写一句给观众的对外播报，之后换了一个判断时再更新一句结论。")
TEMP_REMINDER = ("（系统）你已经思考了约 {s} 秒没有更新控制台解说。"
                 "请调用 narrate 写一句结论性的判断（显示在控制台），之后换了一个判断时再更新一句结论。")


def narrate_reminder(cfg, seconds: float) -> str:
    """解说计时满了时提醒的话：开了"仅录制解说"时提醒更新控制台解说。"""
    return (TEMP_REMINDER if getattr(cfg, "formal_thought", False) else LIVE_REMINDER).format(s=int(seconds))


def effort_line(metrics) -> str:
    st = metrics.state
    line = f"推理强度：{st.effort}"
    if st.effort_pending:
        line += f"（已申请切换为 {st.effort_pending}，结束本轮后生效）"
    return line


# 只接受本机与容器（经 host.docker.internal）的请求，防止 DNS 重绑定
TRANSPORT_SECURITY = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=["127.0.0.1:*", "localhost:*", "host.docker.internal:*"],
    allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://host.docker.internal:*"],
)


NO_RETRY_NOTE = ("\n本次运行限制模拟规划轮次：本章每进入一个没来过的房间按房间大小存入轮次（一屏大小的房间 {n} 轮，房间的长、高每变成 {s} 倍"
                 "轮次就乘 {s}，向上取整，至少 {n} 轮），在游戏里死亡补 {d} 轮，没用完的留给本章后面的房间；剩余轮数写在观测头部。{rule}"
                 "自动重试关闭：计划文件里的 retry 会被忽略。")
RULE_SIM = ("一次有效主控批量预测消耗一轮，执行前检查并扣费；余额不足拒绝模拟，文件与普通程序仍可用。"
            "/workspace/game/rounds.json仅供查看，权威账本由主控持有；模拟只能在试玩运行时请求。")
RULE_ALL = "工作区操作不占规划轮次，不受游玩额度限制；游戏工具仍按当前试玩状态和额度执行。"
PLAYBACK_NOTE = "主控预测完成的路线可以画进游戏给观众看；回放不推进游戏，不计入章节计时，也不额外扣费。"
AGENT_PLAYBACK_NOTE = "用模拟器推演过的路线，系统会按已刷新的记录画进游戏给观众看（搜索进行中也会画；不推进游戏、不计入章节计时），详见\"规划回放\"。"


def build_server(session: GameSession, study: KbStudy | None = None, *, catalog: bool = False) -> MCPServer:
    server = RecordedMCPServer(session, name="celeste", instructions="《蔚蓝》游戏工具：observe 查看当前帧，act 推进若干帧。",
                       log_level="WARNING")
    metrics = session.metrics
    journal = server.journal
    accounting = getattr(session, 'planning_budget', None)
    from .sim_mode import agent_sim
    legacy_sim = agent_sim(session.cfg)
    ws_note = (AGENT_SIM_NOTE if legacy_sim else SIM_NOTE) if session.cfg.sim else WORKSPACE_NOTE
    ws_note = ws_note.replace('/workspace/', workspace_reference(session.cfg, session.workspace) + '/')
    explore = is_explore(session.cfg)
    # 工具按模式注册（modes.game_tools）：narrate 所有模式都有；exit_level 只在直播模式（用户要求时退出关卡）；
    # cutscene 在探索、直播或 --cutscene-mode agent 时；simulate 只在探索模式开了限额短路线预测时。
    # 所有模式都开放 stop_run：智能体报告任务阻塞，主控暂停试玩等用户处理（不结束运行，章节内保持冻结，菜单正常运行）。
    tools = set(game_tools(session.cfg))
    tool_exit_level = "exit_level" in tools
    tool_cutscene = "cutscene" in tools
    tool_simulate = "simulate" in tools
    tool_travel = "travel" in tools            # 计划外地图开着时：请主控代为换图（travel.py）
    session.cutscene_tool = tool_cutscene      # 没有剧情工具时，HUD 不提供"剧情交给智能体"的切换
    session.travel_tool = tool_travel          # 运行中打开计划外地图时，说明按有没有 travel 写（detour.notice）
    # 截图只在进入新房间时（以及主动 observe 时）附上；同时给出整个房间的实体与地图，平时只描述画面附近
    # 思考与工具时间由主控按 Claude Code 输出流里的 tool_use / tool_result 事件统计（见 metrics.py），这里不计时
    state = {"described_room": None}
    delivery = ObservationDelivery()
    sent_mini_dialogues = set()

    def reset_observation_delivery():
        nonlocal delivery
        delivery = ObservationDelivery()
        state['described_room'] = None

    session.reset_observation_delivery = reset_observation_delivery

    def observation_context(obs, *, force=False, compact=False):
        files_enabled = workspace_capabilities(session.cfg).programs
        context, file_context, candidate = delivery.prepare(
            session, obs, files_enabled=files_enabled, force=force, compact=compact)
        # Bridge entity IDs restart with the game process as well as on a bridge reload.
        epoch = (getattr(session, 'game_process_id', None), getattr(session, 'reload_epoch', 0))
        new_dialogues = set()
        story = []
        for item in obs.get('story') or []:
            if item.get('kind') == 'mini_dialogue' and type(item.get('id')) is int:
                key = (epoch, item['id'])
                if key in sent_mini_dialogues or key in new_dialogues:
                    continue
                new_dialogues.add(key)
            story.append(item)
        visible_obs = {**obs, 'story': story} if 'story' in obs else obs
        return context, file_context, (candidate, new_dialogues), visible_obs

    def commit_observation(candidate):
        geometry, new_dialogues = candidate
        delivery.commit(geometry)
        sent_mini_dialogues.update(new_dialogues)

    def room_key(obs: dict):
        level = obs.get("level") or {}
        return (level.get("sid"), level.get("room"))
    call_lock = asyncio.Lock()
    # Shared with runtimes that invoke MCP directly, rather than forwarding calls.
    session.tool_lock = call_lock

    def begin() -> None:
        if accounting is not None:
            accounting.start()
        if not metrics.playing:
            # 第一次真正执行游戏工具：准备阶段结束，现实用时从这里开始
            metrics.start_play()
            print(f"[run] 开始游玩：准备阶段用时 {metrics.state.study_s:.0f} 秒"
                  + (f"，知识库已读 {study.progress():.0%}" if study else ""), flush=True)

    def reload_ticket():
        return (getattr(session, 'reload_epoch', 0), getattr(session, 'reload_observation_required', False),
                getattr(session, 'token_motion_epoch', 0))

    token_notes = []

    async def flush_tokens():
        before = getattr(metrics.state, 'token_frames', 0)
        flush = getattr(session, 'flush_token_drift', None)
        if flush is not None:
            await flush()
        if notice := getattr(session, 'token_menu_notice', None):
            session.token_menu_notice = None
            token_notes.append(notice)
        return getattr(metrics.state, 'token_frames', 0) - before

    def take_token_notes():
        notes = token_notes[:]
        token_notes.clear()
        return notes

    def repayment(paid):
        batch = (getattr(metrics.state, 'token_drift', None) or {}).get('batch') or {}
        result = {'frames': paid, 'stop': batch.get('stop'), 'batch_id': batch.get('id')}
        if notice := token_observe_notice(session):
            result['notice'] = notice
        return result

    def token_boundary(fn):
        @wraps(fn)
        async def wrapped(*args, **kwargs):
            if not getattr(session.cfg, 'token_drift', False):
                return await fn(*args, **kwargs)
            before = getattr(metrics.state, 'token_frames', 0)
            accounted_frames = metrics.state.frames_played + metrics.state.frames_auto + before
            accounted_s = metrics.state.play_game_s + metrics.state.auto_game_s
            ack_frames, ack_s = getattr(session, 'token_ack_frames', 0), getattr(session, 'token_ack_s', 0.0)
            try:
                return await fn(*args, **kwargs)
            except TokenMenuBoundary as error:
                async with journal.execution(call_lock):
                    missing_frames = max(0, getattr(session, 'token_ack_frames', 0) - ack_frames -
                                         (metrics.state.frames_played + metrics.state.frames_auto +
                                          getattr(metrics.state, 'token_frames', 0) - accounted_frames))
                    missing_s = max(0.0, getattr(session, 'token_ack_s', 0.0) - ack_s -
                                    (metrics.state.play_game_s + metrics.state.auto_game_s - accounted_s))
                    if missing_frames or missing_s:
                        metrics.add(frames_played=missing_frames, play_game_s=missing_s)
                    await flush_tokens()
                    paid = getattr(metrics.state, 'token_frames', 0) - before
                    obs, image = session.token_last_observation or (session.last_obs or {}, None)
                    context, file_context, candidate, visible_obs = observation_context(obs, force=True)
                    content = images(obs, image, room_view=True)
                    note = (str(error) + f' 本次已补推进 {paid} 帧，'
                            + ('待补余额仍按账本保留。' if getattr(session, 'token_debt_pending', lambda: 0)() else '')
                            + ''.join(take_token_notes())
                            + '下面是最新观测；请重新规划，不重发原菜单宏或旧计划。')
                    if notice := token_observe_notice(session):
                        note += notice
                    elif getattr(session, 'token_observation_required', False):
                        note += '补推进遇到场景中断，请先默认 observe 核验。'
                    content.append(note + '\n\n' + describe_obs(visible_obs, full_room=True, effort=header_line(),
                                   explore=explore, compact_context=True, file_context=file_context) + '\n\n' + context)
                    commit_observation(candidate)
                    state['described_room'] = room_key(obs)
                    journal.detail({'token_boundary': str(error), 'token_repayment': repayment(paid),
                                    'boundary_accounted_frames': missing_frames, 'boundary_accounted_s': missing_s})
                    finish()
                    return content
        return wrapped

    def gated(name, ticket=None) -> str | None:
        """知识库没读完时不执行游戏工具，返回提示。"""
        tool_guard = getattr(session, 'tool_guard', None)
        guard = (lambda: tool_guard(name)) if tool_guard else getattr(session, 'control_guard', None)
        if guard and (note := guard()):
            journal.not_executed()
            return note
        if ticket is not None and (ticket[1] or ticket[0] != getattr(session, 'reload_epoch', 0)
                                   or getattr(session, 'reload_observation_required', False)):
            journal.not_executed()
            if getattr(session, 'practice_load_observation', False):
                return '练习读档已改变起点，请先默认 observe；排队的旧计划未执行。'
            return '桥接已重载，请先默认 observe 获取新观测后重新决定动作；排队的旧计划未执行。'
        if name not in {'observe', 'request_map_entry'} and (getattr(session, 'token_observation_required', False)
                or ticket is not None and ticket[2] != getattr(session, 'token_motion_epoch', 0)):
            journal.not_executed()
            if notice := token_observe_notice(session):
                return '旧动作未执行。' + notice
            return 'Token 推进遇到死亡、换房或剧情，旧动作未执行；请先默认 observe 核验并重新规划。'
        if study is None or study.ready():
            return None
        reader = 'Read'
        if getattr(session.cfg, 'engine', None) == 'codex':
            naming = getattr(session, 'file_tool_name', None)
            reader = (naming('read') if naming else 'read') or '专用读取工具（本会话未登记）'
        journal.not_executed()
        return study.reminder(reader=reader)

    def finish() -> None:
        metrics.update(status="thinking")

    def header_line(freeze: bool = True, levels_line: bool = True) -> str:
        line = effort_line(metrics)
        if levels_line:
            line += f"\n当前 act 帧数范围：{act_frame_min(session.cfg)}～{act_frame_cap(session.cfg)} 帧（以当前设置为准）"
        levels = getattr(session, 'effort_levels', lambda: [])() if levels_line else []
        if levels:
            line += "\n可选推理强度：" + "、".join(levels)
        energy = getattr(metrics.state, "sim_energy", None)
        if energy:
            line += f"\n模拟体力：{energy['balance']}/{energy['capacity']}（预测花费体力，真实操作和首次到新房间补充）"
        if accounting is not None and accounting.enabled:
            line += "\n" + accounting.status_line()
        # 探索模式开了思考僵直：这次冻结已累计的时间与预计僵直（act 的结果里另有这次冻结的说明，不再重复）
        text = getattr(session, "freeze_line", lambda: "")() if freeze or getattr(session.cfg, 'token_drift', False) else ""
        if text:
            line += "\n" + text
        return line

    def credit(obs: dict) -> None:
        """规划轮次：进入本章没来过的房间就存入轮次。"""
        if accounting is not None:
            level = obs.get("level") or {}
            chapter = level.get('sid')
            if getattr(session, 'planning_budget', None) is not None:
                chapter = f"{chapter}:{level.get('mode', level.get('side', 0))}"
            accounting.on_room(chapter, level.get("room"), level.get("bounds"))

    def images(obs, screenshot=None, *, show_screenshot=True, room_view=True):
        """room_view：这次是进新房间或 observe（--collision-image room 时只在这时附碰撞图）。"""
        if not session.cfg.images:
            return []
        def tagged(data, role):
            block = Image(data=data, format='png').to_image_content()
            level = obs.get('level') or {}
            block.meta = {'celeste': {'role': role, 'frame': obs.get('frame'),
                                      'sid': level.get('sid'), 'room': level.get('room')}}
            return block
        content = []
        if screenshot and (show_screenshot or (obs.get('screenshot') or {}).get('scope') in {'story_hud', 'map_menu'}):
            content.append(tagged(upscale_png(screenshot), 'screenshot'))
        image_mode = collision_image_mode(session.cfg)
        if image_mode == 'off' or (image_mode == 'room' and not room_view):
            return content                     # 碰撞图照样写进工作区（game/collision.json 的 image），需要时自己读
        renderer = getattr(session, 'collision_png', None)
        try:
            collision = renderer(obs) if renderer is not None else render_collision_view(obs)
        except Exception as exc:  # noqa: BLE001
            # 画图失败时游戏可能已经推进：照常返回结果，只少这张图（报错会让智能体以为没执行而重发同样的按键）
            journal.log_failure(exc, phase='render_collision')
            file_root = workspace_reference(session.cfg, session.workspace)
            content.append(f'（这次没有附碰撞图：画图失败；碰撞数据仍在 {file_root}/game/latest_obs.json。）')
            return content
        if collision is not None:
            content.append(tagged(collision, 'collision'))
        return content

    def completion_notice():
        if getattr(session, 'done', False):
            return f"【{session.done_reason}】本次试玩已结束，请直接结束本轮。"
        return None

    @server.tool(name="observe", description=fill(observation_tool_description(session.cfg, 'observe'), session.cfg), structured_output=False)
    @token_boundary
    async def observe(detail: str = 'overview', region: list[float] | None = None, offset: int = 0,
                      limit: int = 32, snapshot_id: str | None = None) -> list:
        async with journal.execution(call_lock):
            if (note := gated('observe')) is not None:
                return [note]
            if detail == 'time':
                if region is not None or offset or limit != 32 or snapshot_id is not None:
                    return ['时间查询只需 detail="time"，不接受区域或分页参数。']
                return [json.dumps(session.time_snapshot(), ensure_ascii=False, separators=(',', ':'))]
            begin()
            try:
                if detail == 'player':
                    if region is not None or offset or snapshot_id is not None:
                        return ['player 查询不接受区域或分页参数。']
                    with session.lock:
                        cached = session.last_obs or {}
                        if cached.get("frame") is None:
                            raise ValueError("尚无观测缓存，请先默认observe。")
                        player = {key: cached.get(key) for key in ('frame', 'player', 'controllable')}
                        player.update({key: (cached.get('level') or {}).get(key) for key in ('sid', 'room')})
                    return [json.dumps(player,ensure_ascii=False,separators=(',', ':'))]
                if detail == 'geometry':
                    with session.lock:
                        page = geometry_page(session.last_obs or {}, region=region, offset=offset, limit=limit,
                                             expected_snapshot=snapshot_id)
                    return [json.dumps(page,ensure_ascii=False,separators=(',', ':'))]
                if detail != 'overview' or region is not None or offset or snapshot_id is not None:
                    return ['区域或分页查询请用 detail="geometry"；默认 overview 会获取新观测。']
                await flush_tokens()
                token_change = getattr(session, 'token_change_notice', None)
                obs, image = await asyncio.to_thread(session.observe)
                session.token_observation_required = False  # The new overview acknowledges the prior boundary.
                session.token_change_notice = None
                paid = await flush_tokens()
                if paid and session.token_last_observation is not None:
                    obs, image = session.token_last_observation
                observed_epoch = getattr(session, 'reload_epoch', 0)
                credit(obs)
                context, file_context, candidate, visible_obs = observation_context(obs, force=True)
                content = images(obs, image)
                notes = (getattr(session, "observe_notes", None) or []) + take_token_notes()
                if token_change:
                    notes.insert(0, token_change)
                if notice := token_observe_notice(session):
                    notes.append(notice)
                content.append(("主控：" + "；".join(notes) + "\n\n" if notes else "")
                               + describe_obs(visible_obs, full_room=True, effort=header_line(), explore=explore, compact_context=True, file_context=file_context)
                               + "\n\n" + context
                               + ("\n" + ws_note if session.workspace and not file_context else ""))
                if task := getattr(session, 'map_task', None):
                    content.append('当前地图目标状态\n' + json.dumps(task.status(), ensure_ascii=False))
                if notice := completion_notice():
                    content.append(notice)
                commit_observation(candidate)
                state["described_room"] = room_key(obs)
                acknowledge = getattr(session, 'acknowledge_reload_observation', None)
                if acknowledge:
                    acknowledge(observed_epoch)
                return content
            except ValueError as exc:
                journal.log_failure(exc, phase='observe')
                return [str(exc)]
            finally:
                finish()

    rule = RULE_SIM if session.cfg.sim else RULE_ALL
    act_description = observation_tool_description(session.cfg, 'act') + (NO_RETRY_NOTE.format(n=session.cfg.rounds_per_room, d=session.cfg.death_bonus, rule=rule,
                                                                                                s=f"{float(session.cfg.room_scale or 2.0):g}")
                                         if session.cfg.pause_limit else "")
    if session.cfg.playback and session.cfg.sim:
        act_description += AGENT_PLAYBACK_NOTE if legacy_sim else PLAYBACK_NOTE
    from .detour import act_note
    act_description += act_note(session.cfg)      # 开了计划外地图才有；关时与原来相同

    @server.tool(name="act", description=fill(act_description, session.cfg), structured_output=False)
    @token_boundary
    async def act(thought: str, inputs: list[str] | None = None, plan_file: str | None = None,
                  stop_on: list[str] | None = None, input_format: str | None = None,
                  transition_input: str | None = None) -> list:
        ticket = reload_ticket()
        async with journal.execution(call_lock):
            if (note := gated('act', ticket)) is not None:
                return [note]
            await flush_tokens()
            if (note := gated('act', ticket)) is not None:
                return [note]
            begin()
            try:
                deaths_before = metrics.state.deaths
                metrics.decision_begin()
                result = None
                try:
                    options = {'input_format':input_format} if input_format is not None else {}
                    if transition_input is not None:
                        options['transition_input'] = transition_input
                    outcome = await asyncio.to_thread(session.act, inputs, thought, stop_on, plan_file, **options)
                    paid = await flush_tokens()
                    if paid and session.token_last_observation is not None:
                        outcome.obs, outcome.image_b64 = session.token_last_observation
                        outcome.result['token_repayment'] = repayment(paid)
                        batch = (getattr(metrics.state, 'token_drift', None) or {}).get('batch') or {}
                        source = '暂停累计的 Token 已补推进' if batch.get('origin') == 'deferred' else 'Token 已推进'
                        outcome.auto_notes.append(f'{source} {paid} 帧，停止原因 {batch.get("stop")}；下面是结算后观测，原计划未执行的部分不自动继续。')
                        if notice := token_observe_notice(session):
                            outcome.auto_notes.append(notice)
                    outcome.auto_notes.extend(take_token_notes())
                    result = outcome.result
                    journal.detail({'result': compact_step(outcome.result), 'attempts': outcome.attempts,
                                    'auto_frames': outcome.auto_frames, 'auto_notes': outcome.auto_notes})
                finally:
                    metrics.decision_end(result)
                save_context = bool(getattr(session.cfg, "save_context", False))
                parts = [describe_step(outcome.result, max_rows=8, brief=save_context,
                                       one_map_completion=bool(getattr(session, 'map_task', None)))]
                if accounting is not None:
                    accounting.on_death(metrics.state.deaths - deaths_before)
                    credit(outcome.obs)
                if len(outcome.attempts) > 1:
                    parts.insert(0, describe_attempts(outcome.attempts))
                if outcome.auto_notes:
                    parts.append("；".join(outcome.auto_notes))
                if notice := completion_notice():
                    parts.append(notice)
                new_room = room_key(outcome.obs) != state["described_room"]
                # 节省上下文：同一房间里省略每次都一样的样板（进新房间时照常给全）
                brief = save_context and not new_room
                context, file_context, candidate, visible_obs = observation_context(outcome.obs, force=new_room, compact=brief)
                if (not new_room and (visible_obs.get('screenshot') or {}).get('mini_dialogue_only')
                        and not any(item.get('kind') == 'mini_dialogue' for item in visible_obs.get('story') or [])):
                    visible_obs = {**visible_obs, 'screenshot': None}
                if new_room:
                    parts.append("【进入新房间】完整碰撞数据已更新到当前观测文件。" if file_context else "【进入新房间】下面是截图、完整碰撞图及精确布局；后续只返回相对此布局的变化。")
                parts.append(describe_obs(visible_obs, full_room=new_room, effort=header_line(freeze=False, levels_line=not brief),
                                          explore=explore, compact_context=True, file_context=file_context, brief_room=brief))
                parts.append(context)
                if session.workspace and not file_context:
                    parts.append(ws_note)
                content = images(visible_obs, outcome.image_b64, show_screenshot=new_room, room_view=new_room)
                content.append("\n\n".join(parts))
                commit_observation(candidate)
                state["described_room"] = room_key(outcome.obs)
                return content
            except RecordingHalt as err:
                journal.log_failure(err, phase='act_recording')
                return [f'录制交接未完成：{err}。出错的推进请求未发送，之前已执行的输入不重复；试玩已暂停，等待处理。']
            except ActError as err:
                journal.log_failure(err, phase='act')
                current = journal.current.get()
                if (current is not None and current['before'].get('decision') is not None
                        and current['before']['decision'] == getattr(session, 'decision_index', None)):
                    # GameSession validates plans before incrementing decision_index;
                    # failures after that boundary may already have sent inputs.
                    journal.not_executed()
                    return [f"动作未执行（没有消耗任何游戏帧）：{err}"]
                return [f"动作处理失败：{err}。执行范围未确认，可能已有输入执行；"
                        "请核对调用记录和最新观测，不要重发原动作。"]
            finally:
                finish()

    def optional_tool(enabled: bool, **kw):
        if 'description' in kw:
            kw['description'] = fill(kw['description'], session.cfg)
        # 不需要的工具不注册：装饰器原样返回函数，不进 MCP 工具列表
        return (lambda fn: server.tool(**kw)(token_boundary(fn))) if enabled else (lambda fn: fn)

    @server.tool(name='stop_run',
                 description='报告任务必需步骤的阻塞。reason 以「类别ID：」开头；类别不明时工具会返回可选类别。'
                 '首次有效分类计为第 1 次，按回执确认，主控缺陷共 2 次，其他问题共 3 次后才暂停。'
                 f'阻塞说明写明状态、尝试及所需协助，最长 {STOP_REASON_MAX} 字。普通死亡、自动等待交回控制、单次工具拒绝不足以判定阻塞。'
                 '主控有可用的入场或重生恢复路径时会返回下一步。报告被接受并暂停时结束本轮等待用户。'
                 '暂停或知识库未读完时仍可报告真实阻塞。',
                 structured_output=False)
    async def stop_run(reason: str) -> list:
        async with journal.execution(call_lock):
            tool_guard = getattr(session, 'tool_guard', None)
            if tool_guard and (note := tool_guard('stop_run')):
                journal.not_executed()
                return [note]
            try:
                result = await asyncio.to_thread(session.stop_run, reason)
                journal.detail(result)
            except ActError as err:
                journal.log_failure(err, phase='stop_run')
                return [str(err)]
            if result['status'] != 'reported':
                if result['status'] == 'classification_required':
                    choices = '\n'.join(
                        f'- {item["id"]}（{item["label"]}，共 {item["required_steps"]} 次）：{item["criterion"]}'
                        for item in result['categories'])
                    tail = ('本次未暂停。请按最新可核实证据选择一个类别，提交「类别ID：阻塞说明」。'
                            '有自己能做的下一步，或证据与任一类别不符时，继续处理。\n' + choices)
                elif result['status'] == 'confirmation_required':
                    from .stop_confirmation import wording
                    tail = (f'本次未暂停。{result["category_label"]}已提交 {result["step"]}/{result["required_steps"]} 次。'
                            f'\n复核要求：{result["criterion"]}\n{wording()}\n'
                            f'reason 以「{result["confirmation_prefix"]}」开头，后接复核证据及用户需要做的事（{STOP_REASON_MAX} 字以内）。')
                elif result['status'] == 'recovery_available':
                    progress = result['transition']
                    recovery_note = ('Token 会按空输入继续推进重生。可用 observe 读取当前状态，或按画面显式发送确认。'
                                     if session.token_death_recovering(session.last_obs or {}) else
                                     '重生时可按画面用 act 显式确认以缩短部分死亡动画，或选择 observe / cutscene(watch) 正常速度有界等待。')
                    tail = (f'当前为已核实的入场或重生过渡，累计推进 {progress["advanced_frames"]} 帧，'
                            f'剩余等待预算 {progress["remaining_frames"]} 帧。60 帧约为 1 秒。'
                            f'{recovery_note}'
                            '此次报告没有推进游戏或触发暂停。')
                else:
                    tail = '相同状态及证据的报告已记录为诊断。请检查最新观测或提供新故障证据。此次报告没有再次触发暂停。'
                    if note := result.get('control_note'):
                        tail += note
                return [json.dumps(result, ensure_ascii=False) + '\n' + tail]
            publish(session.run_dir, f"system:agent-stop:{len(session.agent_stop['reports'])}",
                    f'智能体报告任务阻塞（{result["category_label"]}）：' + result['reason'] +
                    ('；试玩已暂停，等待用户处理。' if result['paused'] else ''),
                    role='system', kind='系统')
            tail = ('主控已把试玩暂停，章节内保持冻结，菜单正常运行，等待用户处理。请结束本轮，不再调用工具。' if result['paused']
                    else '主控已记下阻塞原因，等待用户处理。请结束本轮，不再调用工具。')
            return [json.dumps(result, ensure_ascii=False) + '\n' + tail]

    @optional_tool(catalog or getattr(session, 'map_task', None) is not None, name='request_map_entry',
                   description='向用户申请进入已加载但在当前地图任务范围外的具体地图。提交实际 SID、原生 mode 和理由。'
                               '由用户决定，不用反复查询；没有别的事可做时结束本轮。重复提交返回现有决定。', structured_output=False)
    async def request_map_entry(sid: str, mode: int, reason: str) -> list:
        async with journal.execution(call_lock):
            if (note := gated('request_map_entry')) is not None:
                return [note]
            try:
                request = await asyncio.to_thread(session.request_map_entry, sid, mode, reason)
            except ValueError as err:
                journal.not_executed()
                raise ToolError(str(err)) from err
            if request.get('sync_pending'):
                request = {**request, 'note': '用户决定已保存，桥接同步尚未确认，请勿尝试入场。'}
            elif request['state'] == 'pending':
                request = {**request, 'note': '等用户决定，不用反复查询。可以先做范围内的其他事；没有别的事可做时结束本轮' + (
                    '。' if getattr(session.cfg, 'external_player', None) else '，有了结果主控会告诉你并继续。')}
            return [json.dumps(request, ensure_ascii=False)]

    @optional_tool(getattr(session, 'allow_goal_report', True) and not getattr(session, 'map_task', None), name='finish_goal',
                 description='本次试玩进入过关卡后，用户交代的整次试玩任务确实达成且未设置自动停止条件时使用。'
                 'goal 填写用户实际交代的目标，有登记时须使用当前登记的原文；evidence 说明实际达成的结果及具体依据（1～1000 字）。'
                 '只能报告用户任务，不能自行改小范围、用预测或部分进展充当完成。'
                 '已有自动停止条件时等主控核验；整章通关仍须按当前剧情与结算规则处理。'
                 '接受后主控正常收尾并保存录像，不发送游戏输入。', structured_output=False)
    async def finish_goal(goal: str, evidence: str) -> list:
        ticket = reload_ticket()
        async with journal.execution(call_lock):
            if (note := gated('finish_goal', ticket)) is not None:
                return [note]
            await flush_tokens()
            if (note := gated('finish_goal', ticket)) is not None:
                return [note]
            try:
                report = await asyncio.to_thread(session.finish_goal, goal, evidence)
            except ActError as err:
                journal.not_executed()
                raise ToolError(f'未结束试玩：{err}。没有发送游戏输入。') from err
            except OSError as err:
                journal.not_executed()
                raise ToolError(f'无法保存目标达成报告，试玩仍在进行。可重试提交。没有发送游戏输入。{err}') from err
            journal.detail(report)
            try:
                publish(session.run_dir, 'system:goal-completed-by-agent',
                        f"主控已接受智能体的目标达成报告：{report['goal']}。依据：{report['evidence']}",
                        role='system', kind='系统')
            except OSError as err:
                journal.log_failure(err, phase='publish_goal')
            return ['主控已记录目标及达成依据，按智能体报告结束试玩并收尾录像。没有发送游戏输入。请结束本轮。']

    @optional_tool(catalog or 'start_speedrun_recording' in tools, name='start_speedrun_recording',
                   description='限时整章速通：输入准备好后，在当前存档的稳定选章界面开启录像。确认成功后，从目标章节开头执行准备好的输入。',
                   structured_output=False)
    async def start_speedrun_recording() -> list:
        ticket = reload_ticket()
        async with journal.execution(call_lock):
            if (note := gated('start_speedrun_recording', ticket)) is not None:
                return [note]
            await flush_tokens()
            if (note := gated('start_speedrun_recording', ticket)) is not None:
                return [note]
            begin()
            try:
                return [await asyncio.to_thread(session.start_speedrun_recording)]
            except ActError as err:
                journal.log_failure(err, phase='start_speedrun_recording')
                raise ToolError(str(err)) from err
            finally:
                finish()

    from .detour import map_rule
    @optional_tool(catalog or 'goto_room' in tools, name='goto_room',
                   description='已进入目标关卡时，列出当前地图有重生点的房间（省略参数），或跳到该地图的指定房间。spawn_index 从 0 起算，按列表中的重生点顺序。跳房使本趟计时变灰，已有录像继续。原生重开可恢复有效计时。',
                   structured_output=False)
    async def goto_room(room: str | None = None, spawn_index: int | None = None) -> list:
        ticket = reload_ticket()
        async with journal.execution(call_lock):
            if (note := gated('goto_room', ticket)) is not None:
                return [note]
            await flush_tokens()
            if (note := gated('goto_room', ticket)) is not None:
                return [note]
            begin()
            try:
                result = await asyncio.to_thread(session.goto_room, room, spawn_index)
                journal.detail(result)
                return [json.dumps(result, ensure_ascii=False) + ('\n请先 observe 再安排下一次动作。' if room is not None else '')]
            except ActError as err:
                journal.log_failure(err, phase='goto_room')
                raise ToolError(str(err)) from err
            finally:
                finish()

    @optional_tool(catalog or 'practice_savestate' in tools, name='practice_savestate',
                   description='限时速通的未录制练习。status 查询槽 1 和 2；save 从可操作帧存当前状态；load 恢复同存档及地图的槽，计时变灰。读档后先默认 observe，再用新 request_id 预测或重新提交输入。',
                   structured_output=False)
    async def practice_savestate(action: str = 'status', slot: int | None = None) -> list:
        ticket = reload_ticket()
        async with journal.execution(call_lock):
            if (note := gated('practice_savestate', ticket)) is not None:
                return [note]
            begin()
            try:
                result = await asyncio.to_thread(session.practice_savestate, action, slot)
                journal.detail(result)
                return [json.dumps(result, ensure_ascii=False) +
                        ('\n请先默认 observe，再模拟或发送新动作。' if action == 'load' else '')]
            except ActError as err:
                journal.log_failure(err, phase='practice_savestate')
                raise ToolError(str(err)) from err
            finally:
                finish()

    @optional_tool(catalog or 'switch_target' in tools, name='switch_target',
                   description='切换本次速通的目标章节与面：chapter 填章节编号或名称，side 填 A／B／C（默认 A）。之后入场门禁、goto_room、练习存读档与有效通关都按新目标，原目标这一趟不再计入；主控不代为换图，请自己用暂停菜单返回地图、在选章界面进入新目标，进入后主控确认。还没进入时再切换会覆盖上一次，切回原目标即撤销。不推进游戏。',
                   structured_output=False)
    async def switch_target(chapter: int | str, side: str = 'A') -> list:
        async with journal.execution(call_lock):
            if (note := gated('switch_target')) is not None:
                return [note]
            try:
                result = await asyncio.to_thread(session.switch_target, chapter, side)
            except ActError as err:
                journal.not_executed()
                raise ToolError(str(err)) from err
            journal.detail(result)
            return [json.dumps(result, ensure_ascii=False)]

    @optional_tool(catalog or 'console_command' in tools, name='console_command',
                   description='执行游戏自己的控制台命令，只放行两条：cheat（切换本存档的作弊模式；打开时立即解锁全部章节与 B／C 面，各章章首会出现金草莓）与 hearts [数量]（把本存档的水晶之心设为该数量，不写即全部；核心的心门按心数开）。在从章首开始、计时有效的关卡里不能用。改动在游戏下一次保存时写进存档。不推进游戏。',
                   structured_output=False)
    async def console_command(command: str) -> list:
        async with journal.execution(call_lock):
            if (note := gated('console_command')) is not None:
                return [note]
            try:
                result = await asyncio.to_thread(session.console_command, command)
            except ActError as err:
                journal.not_executed()
                raise ToolError(str(err)) from err
            except (RuntimeError, OSError) as err:
                journal.log_failure(err, phase='console_command')
                raise ToolError(f'控制台命令未确认：{err}。请先 observe 核对存档状态，勿直接重试。') from err
            journal.detail(result)
            return [json.dumps(result, ensure_ascii=False)]

    @optional_tool(tool_exit_level, name='exit_level', description='按用户要求离开当前关卡。默认 finish_run=false：需返回地图权限，仅返回地图继续原任务，不算通关，不停止录像、不清除后续章节；返回后先 observe，只进入当前计划或许可允许的地图，' + map_rule(session.cfg) + '。只有用户明确要求结束整次试玩时才设 finish_run=true：按允许的返回地图或保存退出操作收尾整次任务。不得从“返回地图换章”推断为结束任务；权限不足时说明原因，不以保存退出绕过。', structured_output=False)
    async def exit_level(reason: str, finish_run: bool = False) -> list:
        ticket = reload_ticket()
        async with journal.execution(call_lock):
            if (note := gated('exit_level', ticket)) is not None:
                return [note]
            await flush_tokens()
            if (note := gated('exit_level', ticket)) is not None:
                return [note]
            begin()
            try:
                result = await asyncio.to_thread(session.exit_level, reason, finish_run)
                journal.detail(result)
            except TokenMenuBoundary:
                raise
            except (ActError, RuntimeError) as err:
                raise ToolError(str(err)) from err
            finally:
                finish()
            tail = ('已离开关卡，本次任务已结束，请结束本轮，不再调用游戏工具。' if result['run_finished'] else
                    '已离开关卡，停止目标已触发，请结束本轮，等待用户处理。' if result['stop_requested'] else
                    '已返回地图，本次任务继续，后续章节目标与录制保持。请先 observe 查看当前菜单，再自行进入许可的目标地图。')
            return [json.dumps(result,ensure_ascii=False) + '\n' + tail]

    from .travel import description as travel_description
    @optional_tool(tool_travel, name='travel', description=travel_description(), structured_output=False)
    async def travel(chapter: int | str, thought: str, checkpoint: int | str = 0) -> list:
        ticket = reload_ticket()
        async with journal.execution(call_lock):
            if (note := gated('travel', ticket)) is not None:
                return [note]
            await flush_tokens()
            if (note := gated('travel', ticket)) is not None:
                return [note]
            begin()
            try:
                metrics.decision_begin()
                try:
                    obs, image, notes = await asyncio.to_thread(session.travel, chapter, checkpoint, thought)
                    journal.detail({'notes': notes})
                finally:
                    metrics.decision_end(None)
                paid = await flush_tokens()
                if paid and session.token_last_observation is not None:
                    obs, image = session.token_last_observation
                    notes.append(f'菜单恢复后已补推进 {paid} 帧，下面是补推进后的最新观测；请重新规划。')
                    if notice := token_observe_notice(session):
                        notes.append(notice)
                    elif getattr(session, 'token_observation_required', False):
                        notes.append('补推进遇到场景中断，请先默认 observe 核验。')
                    journal.detail({'token_repayment': repayment(paid)})
                credit(obs)
                context, file_context, candidate, visible_obs = observation_context(obs, force=True)
                content = images(obs, image)
                content.append(("主控：" + "；".join(notes) + "\n\n" if notes else "")
                               + describe_obs(visible_obs, full_room=True, effort=header_line(), explore=explore,
                                              compact_context=True, file_context=file_context)
                               + "\n\n" + context
                               + ("\n" + ws_note if session.workspace and not file_context else ""))
                commit_observation(candidate)
                state["described_room"] = room_key(obs)
                return content
            except RecordingHalt as err:
                journal.log_failure(err, phase='travel_recording')
                return [f'录制交接未完成：{err}。换图请求未发送，试玩已暂停，等待处理。']
            except ActError as err:
                journal.log_failure(err, phase='travel')
                return [f"换图未执行：{err}"]
            finally:
                finish()

    @optional_tool(tool_cutscene, name='cutscene', description='剧情可尝试跳过时先交回决定：skip尝试暂停菜单跳过整段，成功后按原速有界等待角色恢复控制或出现下一输入节点。watch等待已核实的入场、重生或桥接明确识别的演出。未知状态交回；入场和重生共享本次过渡的累计等待预算。advance确认当前完整对白、明信片、旧纸的一页或confirm画面，choose选择可见选项index；教学和breathing呼吸小游戏用act。确认后也仅播放已识别动画，旧纸可用act的U/D翻页、B关闭。无需wait，主控不代选或猜测未知界面。', structured_output=False)
    async def cutscene(action: str, choice: int | None = None) -> list:
        ticket = reload_ticket()
        async with journal.execution(call_lock):
            if (note := gated('cutscene', ticket)) is not None:return [note]
            await flush_tokens()
            if (note := gated('cutscene', ticket)) is not None:return [note]
            begin()
            try:
                obs,image,info=await asyncio.to_thread(session.cutscene,action,choice)
                paid = await flush_tokens()
                if paid and session.token_last_observation is not None:
                    obs,image = session.token_last_observation
                    info['token_repayment'] = repayment(paid)
                    info.update(story_input=story_input(obs), story_decision=story_decision(obs),
                                scene=obs.get('scene'), finished=session.done)
                journal.detail(info)
            except ActError as err:
                raise ToolError(str(err)) from err
            new_room = room_key(obs) != state['described_room']
            context, file_context, candidate, visible_obs = observation_context(obs, force=new_room)
            result=images(obs, image, room_view=new_room)
            result.append(json.dumps(info,ensure_ascii=False)+'\n'+describe_obs(visible_obs,full_room=False,effort=header_line(),explore=explore,compact_context=True,file_context=file_context)+'\n'+context)
            if notice := completion_notice():
                result.append(notice)
            commit_observation(candidate)
            state['described_room'] = room_key(obs)
            return result

    @optional_tool(tool_simulate, name='simulate', description='请求主控从当前真实帧批量预测，不推进游戏。仅开启限额能力、配置可用模拟器、试玩运行中且有额度时执行。candidates为按键段数组的数组，或request_file指向工作区JSON候选文件。实际预测必须显式提供request_id用于幂等重取结果，同编号不同内容拒绝；超时不要换编号重放。全部省略只查询额度。速通每次有效批量请求消耗一轮，最多256条/每条6000帧/合计60000帧；探索遵守当前模拟体力规则。', structured_output=False)
    async def simulate(candidates: list[list[str]] | None = None, input_format: str = 'celeste_ai',
                       request_file: str | None = None, request_id: str | None = None) -> list:
        ticket = reload_ticket()
        async with journal.execution(call_lock):
            if (note := gated('simulate', ticket)) is not None:
                return [note]
            await flush_tokens()
            if (note := gated('simulate', ticket)) is not None:
                return [note]
            budget = getattr(session, 'planning_budget', None) or getattr(session, 'sim_energy', None)
            if budget is None:
                return ['本次未启用限额模拟辅助。']
            if candidates is None and request_file is None:
                result = budget.snapshot()
            else:
                if candidates is not None and request_file is not None:
                    return ['candidates 与 request_file 只能提供一个，本次未执行。']
                begin()
                request = {'request_file': request_file} if request_file is not None else {'candidates':candidates}
                if input_format != 'celeste_ai':request['input_format'] = input_format
                if request_id is not None:request['request_id'] = request_id
                try:
                    result = await asyncio.to_thread(session.simulate, request)
                except (ValueError, RuntimeError) as exc:
                    # Business denial and submitted/unknown outcomes must reach the model.
                    # MCP masks uncaught exception details, hiding both scope and next steps.
                    journal.detail({'simulation_notice': str(exc)})
                    journal.log_failure(exc, phase='simulate')
                    return [str(exc)]
                except OSError as exc:
                    journal.log_failure(exc, phase='simulate')
                    return ['模拟处理或持久化失败，执行结果尚未确认；请保留同一 request_id 核验，不更换编号重放请求。']
            journal.detail(result)
            return [json.dumps(result, ensure_ascii=False)]

    # narrate 在所有模式都有：思考期间更新 HUD 的解说
    temp_thoughts = bool(getattr(session.cfg, "formal_thought", False))

    @server.tool(name="narrate", description=fill(NARRATE_TEMP_DESCRIPTION if temp_thoughts else NARRATE_DESCRIPTION,
                                                  session.cfg), structured_output=False)
    async def narrate(thought: str) -> list:
        journal.start_current()
        # 不推进游戏、不受准备阶段限制、不开始计现实用时；只换 HUD 上的解说
        # 开了"仅录制解说"时写的是控制台解说：只进公开历史（控制台），不换游戏内 HUD 上的录制解说
        text = " ".join((thought or "").split())
        if not text:
            return ["thought 不能为空。"]
        from .thought import fit_thought
        text, cut_note = fit_thought(session.cfg, text, temp=temp_thoughts)     # 超长不退回：显示截短后的
        if temp_thoughts:
            metrics.set_temp_thought(text)
        else:
            metrics.set_thought(text)
        metrics.add(narrates=1)
        metrics.narrated()
        try:  # 进 HUD 的公开解说历史（只记这句话本身）
            publish(session.run_dir, f"narrate:{time.time_ns()}", text, kind="临时思考" if temp_thoughts else "解说")
        except OSError as exc:
            journal.log_failure(exc, phase='publish_narration')
        return [("已更新（控制台解说）。" if temp_thoughts else "已更新。") + (cut_note + "。" if cut_note else "")]

    @optional_tool(not getattr(session.cfg, 'external_player', None), name="set_effort",
                   description=SET_EFFORT_DESCRIPTION, structured_output=False)
    async def set_effort(level: str, reason: str = "") -> list:
        journal.start_current()
        # 不推进游戏、不受准备阶段限制，也不开始计现实用时；耗时可以忽略
        level = (level or "").strip()
        if not valid_effort(level):
            return ["推理强度标识格式无效。"]
        policy = getattr(session, 'effort_policy', None)
        if not policy:
            return ["尚未连接可核验模型能力的 agent，不能调整推理强度。"]
        if policy:
            try:
                level = await policy(level) or level
            except RuntimeModelCatalogError as exc:
                journal.log_failure(exc, phase='set_effort')
                raise ToolError(str(exc)) from exc
            except ValueError as exc:
                journal.log_failure(exc, phase='set_effort')
                return [str(exc)]
        current, pending = metrics.state.effort, metrics.state.effort_pending
        if level == current:
            if pending:
                metrics.request_effort(None)
                return [f"已取消切换到 {pending} 的申请，推理强度保持 {current}。"]
            return [f"推理强度已经是 {current}，不需要切换。"]
        metrics.request_effort(level, (reason or "").strip()[:200])
        print(f"[run] 智能体申请把推理强度从 {current} 切换为 {level}：{reason}", flush=True)
        return [f"已登记：推理强度将从 {current} 切换为 {level}。现在请直接结束本轮（回复一句话，不再调用工具），"
                f"系统会立即切换并让你继续；在本轮结束之前仍按 {current} 运行。"]

    return server
