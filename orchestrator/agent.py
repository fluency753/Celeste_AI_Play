"""启动并驱动 Claude Code（无头模式）。

两种运行方式：
- container（默认）：在 Docker 容器里用 docker exec 启动 Claude Code。开放 Bash、Read、Write、Edit、Glob、Grep
  与游戏工具；容器出站只放行 Anthropic 与主控端口，Bash 命令在零网络的沙箱里运行（见 agent-container/）。
- host（仅游戏工具模式）：在本机启动，--tools "" 关闭全部内置工具，只能调用游戏工具。

两种方式共同的措施：--strict-mcp-config 只加载本项目的游戏工具服务；--permission-mode dontAsk 拒绝一切未预先
允许的调用；不读取使用者自己的 Claude Code 配置、CLAUDE.md 与自动记忆；启动时核对工具列表，多出任何工具立即停止。

推理强度：以 --effort 启动（默认 high）。智能体用游戏工具 set_effort 申请调整，本轮结束后主控在同一个会话里发送
/effort <强度>（Claude Code 的斜杠命令，回复 "Set effort level to …" 即为生效），再发消息让它接着玩；
一轮进行中发出的 /effort 要等这一轮结束才会执行，所以只在两轮之间切换。Claude Code 进程重启（额度等待后接回会话）
时用当前强度启动。

Max 额度：默认一直用到额度真正用完（Claude Code 报告限额拒绝）为止；用完时结束 Claude Code 进程，游戏保持冻结，
等到额度重置后用 --resume 接着同一个会话继续（上下文保留），等待时间不计入现实用时；要等超过
--quota-wait-max-hours 才重置时结束本次运行。可选的 --max-usage 让主控在用量到某个比例时提前这样暂停。

模型连不上（断网、接口不可用）：Claude Code 会自己按退避重试；连接类错误重试到第 --net-retry-attempts 次（或它放弃重试、
这一轮以连接错误结束）时，主控认定断网，结束 Claude Code 进程，游戏保持冻结，现实用时与思考僵直从第一次连不上起停表；
之后每隔一段时间从智能体所在的位置（容器里）探测模型接口，连续两次连得上就用 --resume 接着同一个会话继续。
连续断网时等待逐次加长（服务过载时探测总能连上，避免反复重启）；超过 --net-wait-max-hours 结束本次运行。

服务模型被换掉（例如 Opus 5.5 的安全分类器拦下回复后，Claude Code 自动回退到 Opus 4.8，并在这个进程里一直用它）：
回复里出现 fallback 内容块，或（Anthropic 订阅）回复、init 报告的模型与指定模型不同，就当场拦下——之后的游戏工具与
工作区工具一律拒绝，游戏保持冻结，现实用时停表——结束 Claude Code 进程，用 --resume 与指定的具体模型名接着同一个会话；
重启后第一条回复是指定模型才放行。连续 MODEL_RESTARTS 次换不回就保持暂停，等用户在 HUD 继续（再试一次）或中断。
指定模型：命令行写具体模型名（claude-…）时以它为准；写别名（opus）时取本次运行第一次 init 报告的模型，记在
run_state.json 的 model_expected，续跑沿用；换回时用这个具体名字启动，避免别名被解析成别的模型。
"""
from __future__ import annotations

import asyncio
import hashlib
import time
import json
import os
import re
import sys
import uuid
from pathlib import Path

from .config import REPO_ROOT, RunConfig, autocompact_window, compact_budget, find_docker_exe, provider_key_var
from .game_session import GameSession
from .kb_study import KbStudy
from .metrics import Metrics
from .execution import execution_environment, workspace_capabilities
from .play_lifecycle import MAX_IDLE_TURNS
from .prompt_environment import GAME_NAMES
from .session_controls import RuntimeCapabilities, SessionControls
from .session_store import load_json, write_json
from .prompting import (play_prompt, study_prompt, resume_prompt, net_resume_prompt, model_resume_prompt,
                        first_play_prompt)
from .telemetry import publish

NARRATE_TOOL = "mcp__celeste__narrate"   # 所有模式都有：更新 HUD 上的解说（算思考时间，不算工具）
# 放行给 Claude Code 的游戏工具：--permission-mode dontAsk 下，没列在这里的工具登记了也会被直接拒绝
GAME_TOOLS = ['mcp__celeste__' + name for name in GAME_NAMES if name != 'narrate']
# /effort 命令成功时 Claude Code 的回复，例如 "Set effort level to low (this session only): ..."
EFFORT_OK = re.compile(r"^Set effort level to ([A-Za-z0-9][A-Za-z0-9_.-]*)(?=\s|$)")
# 额度用完时 Claude Code 给出的提示（没收到 rejected 限额事件时的后备判断），例如
# "Claude AI usage limit reached|1792766400"、"You've hit your limit · resets 3pm"
LIMIT_TEXT = re.compile(r"usage limit|hit your (?:usage )?limit|rate[ _]limit", re.I)
CONTAINER_BUILTIN_TOOLS = ["Bash", "Read", "Write", "Edit", "Glob", "Grep"]
# 后台任务（Bash 的 run_in_background）配套的工具：停掉后台命令。Claude Code 2.1 起没有 TaskOutput 工具（已移除，
# 改为用 Read 读输出文件）；容器里 Read 只能读工作区与知识库，所以后台命令把输出重定向到工作区文件
BACKGROUND_TOOLS = ["TaskStop"]
MODEL_RESTARTS = 2      # 服务模型被换掉后自动重启换回的次数；连续这么多次都换不回就保持暂停


def model_key(name) -> str:
    """比较模型名用：去掉 [1m] 之类的后缀与结尾的日期（claude-sonnet-4-5-20250929 与 claude-sonnet-4-5 相同）。"""
    text = re.sub(r"\[[^\]]*\]$", "", str(name or "").strip().lower())
    return re.sub(r"-\d{8}$", "", text)
# 模型连不上：没有 HTTP 响应（连接被拒、DNS 失败、超时、断开），或网关/服务不可用、过载
NET_STATUS = frozenset({408, 500, 502, 503, 504, 529})
NET_TEXT = re.compile(r"connect|ECONN|ENOTFOUND|EAI_AGAIN|ETIMEDOUT|ENETUNREACH|EHOSTUNREACH|EPIPE|socket hang up|"
                      r"fetch failed|network|timed? ?out|timeout|overloaded|unavailable|bad gateway|gateway", re.I)
API_ERROR = re.compile(r"API Error|Connection error|Request timed out|overloaded", re.I)
# 容器里探测模型接口：收到任何 HTTP 响应（包括 4xx）就算连得上
PROBE_SCRIPT = ("import sys,urllib.request,urllib.error\n"
                "try:\n urllib.request.urlopen(urllib.request.Request(sys.argv[1],method='HEAD'),timeout=10)\n"
                "except urllib.error.HTTPError:\n pass\n"
                "except Exception:\n sys.exit(3)\n")


def network_error(status, text) -> bool:
    """一次 API 重试 / 一轮错误是不是"连不上"：认证（401/403）与限额（429）不算。"""
    if status in (401, 403, 429) or LIMIT_TEXT.search(str(text or "")):
        return False
    if status is None:
        return True              # 没有 HTTP 响应：连接层面的失败
    try:
        status = int(status)
    except (TypeError, ValueError):
        return bool(NET_TEXT.search(str(text or "")))
    return status in NET_STATUS or (status >= 500 and status != 501)
def tool_label(name: str, tool_input) -> str:
    """HUD"调用工具"一栏：工具名（游戏工具去掉前缀）加一句说明——Bash 用智能体写的 description，文件工具用路径，查找用模式。"""
    short = name.removeprefix("mcp__celeste__")
    args = tool_input if isinstance(tool_input, dict) else {}
    if name == "Bash":
        detail = str(args.get("description") or "").strip() or " ".join(str(args.get("command") or "").split())[:60]
    elif name in ("Read", "Write", "Edit", "NotebookEdit"):
        detail = str(args.get("file_path") or args.get("notebook_path") or "")
    elif name in ("Glob", "Grep"):
        detail = str(args.get("pattern") or "")
    elif short == "set_effort":
        detail = str(args.get("effort") or args.get("level") or "")
    else:
        detail = ""
    detail = " ".join(detail.split())
    return f"{short} · {detail}" if detail else short


def _strip_images(value):
    """写日志时去掉图片的 base64，避免日志膨胀。"""
    if isinstance(value, dict):
        return {k: ("<image omitted>" if k == "data" and isinstance(v, str) and len(v) > 512 else _strip_images(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_images(v) for v in value]
    return value



# 探索模式设成"不限时"时 Bash 的上限：24 小时，实际由整次运行的现实时间上限（--max-minutes）约束
UNLIMITED_PROGRAM_S = 24 * 3600


def background_tasks(cfg) -> bool:
    """容器里的 Claude Code 能不能用后台任务：只有不限额的速通开放（长搜索放到后台，等结果时可以接着想、读别的结果，
    维护者发消息也不会打断后台的搜索）。探索模式有单次规划程序的时长上限、限额规划按轮计量，后台跑的程序会绕过这些限制，
    这两种仍然关闭。游戏照旧只在 act 时推进；后台命令本身不计入工具时间，用前台命令等它时才算。"""
    return getattr(cfg, "mode", "speedrun") == "speedrun" and not getattr(cfg, "pause_limit", False)


def bash_limits_ms(cfg) -> tuple[int, int]:
    """Claude Code 的 Bash 时长（毫秒）：(不写 timeout 时的上限, 写了 timeout 时的最长)。"""
    if getattr(cfg, "mode", "speedrun") == "explore":
        seconds = cfg.explore_program_s if cfg.explore_program_s is not None else UNLIMITED_PROGRAM_S
        cap = int(seconds * 1000)
        return cap, cap
    return int(cfg.bash_default_s * 1000), int(cfg.bash_max_s * 1000)

PROCESS_GRACE_S = 30.0
PROCESS_TERMINATE_S = 10.0
PROCESS_KILL_S = 5.0
DOCKER_CLEANUP_S = 10.0
READER_CLOSE_S = 5.0
NETWORK_PROBE_S = 25.0


def _cleanup_failure(primary, error, label):
    if primary is None:
        return error
    if isinstance(error, asyncio.CancelledError) and not isinstance(primary, asyncio.CancelledError):
        error.add_note(f'取消前已有异常：{type(primary).__name__}: {primary}')
        error.__cause__ = primary
        return error
    if error is not primary:
        primary.add_note(f'{label}失败：{type(error).__name__}: {error}')
    return primary


async def _kill_and_wait(proc, label):
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass  # The child can exit between returncode and the signal.
    try:
        await asyncio.wait_for(proc.wait(), timeout=PROCESS_KILL_S)
    except asyncio.CancelledError as error:
        # Forward cancellation after giving an already-signalled child a bounded
        # chance to be reaped; do not leave a background cleanup task behind.
        try:
            await asyncio.wait_for(proc.wait(), timeout=PROCESS_KILL_S)
        except BaseException as cleanup:
            _cleanup_failure(error, cleanup, f'{label}退出确认')
        raise
    except asyncio.TimeoutError as error:
        raise RuntimeError(f'{label}终止后仍未确认退出') from error


NATIVE_STOP_HOOK_WAIT_S = 2.0   # 托管 Stop 钩子的请求等主控读到对应 hook_started 的上限（秒）


class ClaudeRunner(SessionControls):
    capabilities = RuntimeCapabilities()
    supports_interrupt = True        # 控制台"中断"：结束运行、游戏保持冻结、可续跑
    def __init__(self, cfg: RunConfig, run_dir: Path, session: GameSession, metrics: Metrics,
                 token: str, container: str | None = None, study: KbStudy | None = None,
                 session_id: str | None = None, resume: bool = False, resume_note: str | None = None,
                 playback=None, start_paused=False, prepare_only=False, chat_only=False, naming_only=False,
                 include_task=True, announce_goal=True):
        """resume=True：用 --resume 接着 session_id 这个已有的会话（续跑）；resume_note 不为空时代替开局的第一条消息。"""
        self.cfg = cfg
        self.execution = execution_environment(cfg)
        # 续跑时省略任务目标（include_task/announce_goal=False）只用于 Codex；主控对 Claude 照旧传 True：
        # 续跑、网络或额度恢复、唤起聊天时规则里都带上任务目标与已登记目标（与原来相同）
        self.include_task, self.announce_goal = include_task, announce_goal
        from .efforts import normalize_efforts
        selected = next((m for m in (cfg.provider_info or {}).get('models', []) if m.get('id') == cfg.model), None)
        self.capabilities = RuntimeCapabilities(effort_levels=tuple(normalize_efforts((selected or {}).get('efforts'))))
        self.study = study
        self.playback = playback                 # 规划回放（playback.Playback）：按输出流里的消息把模拟器推演分轮
        self.container = container
        self.run_dir = run_dir
        self.session = session
        self.metrics = metrics
        # 模型档案给 HUD：显示名、上下文上限、实际压缩窗口（docs/开发/设置分层.md）
        from .model_profile import hud_fields
        self.metrics.update(**hud_fields(cfg), effort_levels=list(self.capabilities.effort_levels) or None)
        self.token = token
        self.session_id = session_id or str(uuid.uuid4())
        self._guide_reading = None
        self.resume = resume                     # True：用 --resume 接着已有的会话
        self.resume_note = resume_note
        # 这个会话最近一次送达的规则（runtime_prompt）摘要，记在 run_state.json 的 rules_delivered；
        # 续跑、重接时规则没变就不再附一遍（None：不知道会话里是哪一版，照常附上）
        self._rules_digest = self._delivered_rules_digest() if resume else None
        self._startup_rules_digest = self._rules_inflight = None
        # 续跑追加章节的开场消息（next_chapter_prompt）写明"以这条消息后面的规则为准"，第一条消息必须附上规则
        self._force_rules = bool(resume and resume_note and getattr(cfg, '_extended_plan', None))
        self.quota_until: float | None = None    # 额度到上限：预计重置的时刻（墙钟，秒）
        self.quota_reason = ""
        self.net_down_since: float | None = None  # 模型第一次连不上的时刻（monotonic）；恢复后清空
        self.net_outage = False                  # 已认定断网：结束进程，等网络恢复后接着同一个会话
        self.net_reason = ""
        self.net_streak = 0                      # 连续几次断网之间没有成功回复（用来逐次加长等待）
        self._net_force_first = False            # 恢复后第一条消息不等暂停/聊天空闲，直接发出
        self._windows: dict[str, dict] = {}      # 最近一次限额事件里各窗口的用量与重置时刻
        self.proc: asyncio.subprocess.Process | None = None
        self.turns = 0
        self.idle_turns = 0
        self._tool_calls_this_turn = 0
        self._events = open(run_dir / "agent_events.jsonl", "a", encoding="utf-8")
        self._turn_done = asyncio.Event()
        self._init_checked = False
        self._parked_marked = False
        # 服务模型被换掉：{"expected", "actual", "how", "reason"}；不为空时拦下所有工具（见模块说明）
        self.model_mismatch: dict | None = None
        self._model_failures = 0                 # 连续几次重启都没换回指定模型
        self._model_metrics_paused = False       # 是主控为换模型暂停了计时（用户本来就暂停着时不动）
        self._model_blocked_proc = None          # 已为换模型拦下、正在结束的那个 Claude Code 进程
        self._model_notice = ""                  # 最近一条 informational 事件（例如安全分类器拦下了回复）
        self._expected_model = self._saved_expected_model()
        self.stop_reason = ""
        self._command_active = False             # 正在执行主控自己发出的斜杠命令（/effort）
        self._command_reply = ""
        self.prepare_only, self.chat_only, self.naming_only = prepare_only, chat_only, naming_only
        self.name_result, self.naming_reply = None, None
        self.turn_done = self._turn_done
        self.turn_id = None
        self._interrupt_responses = {}
        self._native_stop_enabled = bool(cfg.native_continuation and container and session is not None
                                         and not (prepare_only or chat_only or naming_only))
        self._native_stop_epoch = None
        self._native_stop_hook_id = None
        self._native_stop_hook_started = asyncio.Event()
        self._native_stop_claimed = False
        self._native_stop_offer = None
        self._native_stop_turn_allowed = True
        self._native_stop_seen = self._native_stop_pending = False
        from collections import deque
        self._native_stop_requests = deque(maxlen=128)
        self._init_controls(disabled=prepare_only, start_paused=start_paused)
        self.action_lock = getattr(session, 'tool_lock', self.action_lock)
        if session is not None and not self.execution.capabilities.needs_container:
            session.host_map_decisions = self.note_reminders.take_map_decisions
        from .output_usage import ClaudeUsage
        self.usage_tracker = ClaudeUsage(metrics, run_dir / 'output_usage.json', self.session_id,
                                        self._record_output_usage)
        if session is not None:
            session.workspace_hook_guard = self._workspace_hook_guard
            if self._native_stop_enabled:
                session.workspace_stop_hook = self._workspace_stop_hook
                session.wall_budget_expired = self._native_wall_budget_expired

    def _native_wall_budget_expired(self):
        with self._wall_budget_lock:
            if self._play_budget_remaining() <= 0:
                self._budget_expired = True
            return getattr(self, '_budget_expired', False)

    async def _workspace_stop_hook(self, request):
        denied = {'continue': False}
        epoch, request_id = request.get('epoch'), request.get('request_id')
        if (not self._native_stop_epoch or epoch != self._native_stop_epoch
                or not isinstance(request_id, str) or len(request_id) != 32
                or request_id in self._native_stop_requests
                or request.get('session_id') != self.session_id):
            return denied
        # 本代的钩子已经连上主控：结果到达时不能再按"钩子没有连上"暂停试玩。
        self._native_stop_seen = True
        try:
            # 钩子的请求可能比主控读到输出流里的 hook_started 早到；等待须短于 stop.py 的 3 秒请求超时。
            await asyncio.wait_for(self._native_stop_hook_started.wait(), NATIVE_STOP_HOOK_WAIT_S)
        except asyncio.TimeoutError:
            return denied
        if (epoch != self._native_stop_epoch or not self._native_stop_hook_id
                or self._native_stop_claimed or request_id in self._native_stop_requests):
            return denied
        self._native_stop_claimed = True
        self._native_stop_seen = True
        self._native_stop_requests.append(request_id)
        if (not self.turn_active or self.turn_done.is_set() or self._native_stop_pending
                or self.paused or self.user_interrupted or self._command_active or not self.metrics.playing
                or self.model_mismatch or self.net_outage or self.quota_until is not None
                or self.note_reminders.has_turn_message() or self._map_wait_requests() is not None
                or self.pending_messages or self.resume_notice or self.metrics.state.effort_pending
                or not self._play_can_start_turn() or self._native_wall_budget_expired()):
            return denied
        idle = 0 if self._tool_calls_this_turn else self.idle_turns + 1
        if idle >= MAX_IDLE_TURNS:
            return denied  # The final result takes the existing idle-turn path.
        reason = self._continue_turn_prompt()
        self._native_stop_offer = (idle, reason)
        return {'continue': True, 'reason': reason}

    def _native_stop_event(self, event):
        subtype, hook_id = event.get('subtype'), event.get('hook_id')
        if not self._native_stop_epoch or event.get('hook_event') != 'Stop' or not isinstance(hook_id, str):
            return
        if event.get('session_id') != self.session_id:
            return
        if subtype == 'hook_started':
            self._native_stop_hook_id = hook_id
            self._native_stop_claimed = False
            self._native_stop_offer = None
            self._native_stop_hook_started.set()
        elif subtype == 'hook_response' and hook_id == self._native_stop_hook_id:
            self._native_stop_hook_id = None
            self._native_stop_hook_started.clear()
            offer, self._native_stop_offer = self._native_stop_offer, None
            if offer is None or event.get('outcome') != 'success':
                return
            try:
                reply = json.loads(event.get('stdout') or '')
            except (ValueError, TypeError):
                return
            idle, reason = offer
            if reply == {'decision':'block', 'reason':reason}:
                self.idle_turns = idle
                self._native_stop_pending = True
                self.metrics.turn_end()
                # The Stop reply is the admission of the next native request.
                # message_start acknowledges it and keeps the full first-token wait.
                self.metrics.turn_begin(runtime='claude')

    def _tool_guard(self, name, arguments=None):
        if not self._native_stop_turn_allowed:
            return '原生续轮正在把控制权交回主控，本次工具未执行。'
        return super()._tool_guard(name, arguments)

    def _workspace_hook_guard(self, request):
        if request.get('session_id') != self.session_id:
            return '工具所属会话不匹配，本次未执行。'
        if self.model_mismatch is not None:
            return (f"服务模型被自动换成了 {self.model_mismatch['actual']}（指定 {self.model_mismatch['expected']}），"
                    "主控已拦下，本次工具未执行。")
        if self.stop_requested or not self.turn_active or self.turn_done.is_set():
            return '发起工具请求的执行器正在退出或轮次已结束，本次未执行；等待当前会话的新指令。'
        if self._native_stop_enabled and (self._native_stop_pending or not self._native_stop_turn_allowed
                                          or self._native_wall_budget_expired()):
            return '主控未确认新的 Claude 轮次或现实预算已耗尽，本次未执行。'
        return None

    async def _validate_effort(self, value):
        if value not in self.capabilities.effort_levels:
            raise ValueError('当前模型可选推理强度：' + ('、'.join(self.capabilities.effort_levels) or '能力列表尚未配置'))

    async def _interrupt_user(self):
        if not self.turn_active or self.user_interrupted or self.turn_done.is_set():
            return
        self.user_interrupted = True
        ident = str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        self._interrupt_responses[ident] = future
        try:
            # Claude Agent SDK control protocol (query.py::_send_control_request).
            packet = {'type': 'control_request', 'request_id': ident,
                      'request': {'subtype': 'interrupt'}}
            self.proc.stdin.write((json.dumps(packet) + '\n').encode('utf-8'))
            await self.proc.stdin.drain()
            await asyncio.wait_for(future, 10)
        except Exception:
            self.user_interrupted = False
            raise
        finally:
            self._interrupt_responses.pop(ident, None)

    async def _next_user_turn(self, fallback, *, opening=False, context=''):
        while self.paused and not self.pending_messages and not self._net_force_first:
            idle = 'chat_idle' if self.chat_only else 'paused'
            if self.metrics.state.status != idle:
                self.metrics.update(status=idle)
            if self.session.done or self.stop_requested:
                return False
            if self.control_task and self.control_task.done():
                await self.control_task
            await asyncio.sleep(.1)
        if self.session.done or self.stop_requested:
            return False
        if self._native_stop_enabled and self._native_wall_budget_expired():
            self.stop_reason = '时间预算用完'
            return False
        rows, self.pending_messages = self.pending_messages, []
        retain_fallback = self._net_force_first
        if self._net_force_first:
            # 网络恢复：先把被打断的这一轮接上（用户这期间发的消息一起带上）
            self._net_force_first = False
        text = self._turn_message(fallback, rows, opening=opening, retain_fallback=retain_fallback, context=context)
        if self.chat_only:
            text += '\n当前为聊天阶段，不连接或操作游戏。' + self._workspace_notice()
        elif self.paused:
            text += '\n' + self._paused_notice()
        await self._send(text)
        for row in rows:
            self.control.mark(row['id'], 'submitted', '已提交给当前 agent 会话')
        return True

    @property
    def effort(self) -> str:
        """当前生效的推理强度（启动参数与 /effort 切换都以它为准）。"""
        return self.metrics.state.effort or self.cfg.effort

    def _model_name(self) -> str:
        """传给 Claude Code 的模型名；第三方提供方可以加后缀（例如 [1m]：按 100 万 token 上下文压缩）。
        服务模型被换掉后重启换回时（Anthropic 订阅），用本次运行的具体模型名启动，不让别名被解析成别的模型。"""
        if not self.cfg.third_party and self._expected_model and self.model_mismatch is not None:
            return self._expected_model
        suffix = (self.cfg.provider_info or {}).get("model_suffix") or "" if self.cfg.third_party else ""
        return self.cfg.model + suffix

    # ------------------------------------------------------------ 服务模型核对

    def _explicit_model(self) -> str | None:
        """命令行写的是具体模型名（claude-…）时返回它；写的是别名（opus、sonnet）时返回 None。"""
        name = str(self.cfg.model or "")
        return name if not self.cfg.third_party and re.fullmatch(r"claude-[a-z0-9][a-z0-9.\-]*", name) else None

    def _saved_expected_model(self) -> str | None:
        """run_state.json 里记下的本次运行的具体模型（只在指定的模型名没变时沿用）。"""
        try:
            state = load_json(self.run_dir / "run_state.json")
        except (OSError, ValueError):
            state = None
        record = state.get("model_expected") if isinstance(state, dict) else None
        if isinstance(record, dict) and record.get("requested") == self.cfg.model and isinstance(record.get("resolved"), str):
            return record["resolved"]
        return self._explicit_model()

    def _remember_expected_model(self) -> None:
        path = self.run_dir / "run_state.json"
        try:
            state = load_json(path)
        except (OSError, ValueError):
            return                               # 准备阶段等还没有 run_state.json：只记在内存
        if not isinstance(state, dict):
            return
        state["model_expected"] = {"requested": self.cfg.model, "resolved": self._expected_model}
        try:
            write_json(path, state, indent=2)
        except OSError as exc:
            print(f"[agent] 未能保存指定模型，只保留在内存：{exc}", flush=True)

    def _expect_model(self, model: str) -> None:
        """system/init 报告的模型：第一次见到时定为本次运行的指定模型；之后（Anthropic 订阅）不同就拦下。"""
        if self._expected_model is None:
            self._expected_model = self._explicit_model() or model
            self._remember_expected_model()
        if not self.cfg.third_party and model_key(model) != model_key(self._expected_model):
            self._model_switched(model, "Claude Code 报告的当前模型")

    def _check_reply_model(self, event: dict, message: dict) -> None:
        """每条回复都核对所用的模型：fallback 内容块（任何提供方）或与指定模型不同（Anthropic 订阅）就拦下；
        拦下之后重启的会话第一条用指定模型的回复到达时放行。"""
        model = message.get("model")
        if event.get("parent_tool_use_id") or not model or model == "<synthetic>":
            return
        fallback = next((block for block in message.get("content") or []
                         if isinstance(block, dict) and block.get("type") == "fallback"), None)
        if fallback is not None:
            self._model_switched((fallback.get("to") or {}).get("model") or model, "回复时自动回退")
        elif (not self.cfg.third_party and self._expected_model
              and model_key(model) != model_key(self._expected_model)):
            self._model_switched(model, "回复所用的模型")
        elif self.model_mismatch is not None:
            self._model_restored(model)

    def _model_switched(self, actual: str, how: str) -> None:
        """当场拦下：之后的工具一律拒绝（game_policy.denial 与工作区钩子都看 model_mismatch），计时停表，结束进程。"""
        if self.stop_reason or (self.model_mismatch is not None and self._model_blocked_proc is self.proc):
            return                               # 这个进程已经拦下、正在结束
        again = self.model_mismatch is not None  # 重启换回后又被换掉
        expected = self._expected_model or self.cfg.model
        self.model_mismatch = {"expected": expected, "actual": actual, "how": how, "reason": self._model_notice}
        self._model_blocked_proc = self.proc
        if self.pause_at is None and not self._model_metrics_paused:
            self.metrics.pause(status="model_wait")
            self._model_metrics_paused = True
        self.metrics.update(thought="")
        reason = f"；之前的提示：{self._model_notice}" if self._model_notice else ""
        text = (f"服务模型{'重启后又' if again else ''}被换成了 {actual}（本次指定 {expected}；{how}{reason}）。"
                "主控已拦下：之后的游戏工具与工作区工具一律不执行，游戏保持冻结，现实用时停表；"
                "正在结束 Claude Code 进程，用指定模型接着同一个会话。")
        print(f"[agent] {text}", flush=True)
        publish(self.run_dir, f"system:model-switch:{int(time.time() * 1000)}", text, role="system", kind="系统")
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()

    def _model_restored(self, model: str) -> None:
        info, self.model_mismatch = self.model_mismatch, None
        self._model_failures = 0
        self._model_notice = ""
        text = f"已换回指定模型 {model}（刚才被换成 {info['actual']}），继续试玩。"
        print(f"[agent] {text}", flush=True)
        publish(self.run_dir, f"system:model-back:{int(time.time() * 1000)}", text, role="system", kind="系统")

    async def _recover_model(self) -> str | None:
        """服务模型被换掉、进程已结束：还没连续换回失败 MODEL_RESTARTS 次就立刻重启（--resume、指定的具体模型名）；
        否则保持暂停，等用户在 HUD 继续（再试）或停止。返回重启后的第一条消息；用户停止时返回 None。"""
        info = self.model_mismatch
        self._model_failures += 1
        if self._model_failures > MODEL_RESTARTS:
            self.paused = True
            if self.pause_at is None:
                self.pause_at = time.monotonic()
            if self._model_metrics_paused:
                self._model_metrics_paused = False   # 计时继续停着，用户点继续时由 HUD 控制恢复
            self.metrics.update(status="paused")
            text = (f"连续 {MODEL_RESTARTS} 次用 {info['expected']} 重启后，回复仍被换成 {info['actual']}：主控换不回指定模型，"
                    "试玩保持暂停，游戏冻结。在 HUD 点“继续”会再试一次；也可以中断，之后续跑。")
            print(f"[agent] {text}", flush=True)
            publish(self.run_dir, f"system:model-paused:{int(time.time() * 1000)}", text, role="system", kind="系统")
            self._failure_callback(text, category='model_mismatch')
            while self.paused and not (self.session.done or self.stop_requested):
                if self.control_task and self.control_task.done():
                    await self.control_task
                await asyncio.sleep(.2)
            if self.session.done or self.stop_requested:
                if not self.stop_reason:
                    self.stop_reason = (self.session.done_reason if self.session.done
                                        else f"服务模型被换成 {info['actual']}，换不回 {info['expected']}")
                return None
            self._model_failures = 0
        elif self._model_metrics_paused:
            self.metrics.resume(quota=False)
            self._model_metrics_paused = False
        print(f"[agent] 用 {info['expected']} 重启 Claude Code，接着同一个会话", flush=True)
        self.resume = True
        self.idle_turns = 0
        study_note = None
        if not self.metrics.playing and self.study is not None and not self.study.ready():
            study_note = self.study.reminder()
        return model_resume_prompt(info["expected"], info["actual"], chat=self.chat_only, study_note=study_note)

    def _provider_env(self) -> dict[str, str]:
        """第三方提供方：接口地址、API 密钥与模型槽位。都经 docker exec -e 名字 从环境传进容器，值不进命令行；
        不传 Claude 订阅令牌，所以订阅令牌不会发给第三方。密钥放进哪个变量看提供方的 key_var（provider_key_var）：
        默认 ANTHROPIC_AUTH_TOKEN，Anthropic 官方接口按 API 密钥计费时是 ANTHROPIC_API_KEY。"""
        info = self.cfg.provider_info or {}
        env = {"ANTHROPIC_BASE_URL": info["base_url"], provider_key_var(info): self.token}
        for key, value in (info.get("env") or {}).items():
            env[key] = str(value).replace("{model_base}", self.cfg.model).replace("{model}", self._model_name())
        return env

    def _credential_names(self) -> list[str]:
        names = list(self._provider_env()) if self.cfg.third_party else ["CLAUDE_CODE_OAUTH_TOKEN"]
        if self._native_stop_epoch:
            names.append('CELESTE_CLAUDE_STOP_EPOCH')
        return names

    def _common_args(self) -> list[str]:
        permission = self.execution.claude_permission_mode
        args = ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                "--model", self._model_name(), "--effort", self.effort,
                "--strict-mcp-config", "--permission-mode", permission,
                *(["--resume", self.session_id] if self.resume else ["--session-id", self.session_id])]
        if self._native_stop_enabled:
            args.append('--include-hook-events')
        autocompact = autocompact_window(self.cfg)
        if autocompact:
            args += ["--autocompact", autocompact]
        return args

    def _delivered_rules_digest(self):
        """run_state.json 里记下的、这个会话最近一次送达的规则摘要；会话编号不同或没有记录时返回 None。"""
        try:
            state = load_json(self.run_dir / "run_state.json")
        except (OSError, ValueError):
            return None
        record = state.get("rules_delivered") if isinstance(state, dict) else None
        if isinstance(record, dict) and record.get("session_id") == self.session_id and isinstance(record.get("sha256"), str):
            return record["sha256"]
        return None

    def _remember_rules(self, digest: str) -> None:
        """规则已经送达这个会话（新会话的系统提示词，或续跑首条消息里附的当前规则）：记进内存与 run_state.json。"""
        self._rules_digest = digest
        path = self.run_dir / "run_state.json"
        try:
            state = load_json(path)
        except FileNotFoundError:
            return                               # 准备阶段等还没有 run_state.json：只记在内存
        except (OSError, ValueError) as exc:
            print(f"[agent] 未能读取 run_state.json，规则送达记录只保留在内存：{exc}", flush=True)
            return
        state["rules_delivered"] = {"session_id": self.session_id, "sha256": digest}
        try:
            write_json(path, state, indent=2)
        except OSError as exc:
            print(f"[agent] 未能保存规则送达记录，只保留在内存：{exc}", flush=True)

    def _confirm_current_rules(self):
        if self._rules_inflight:
            self._remember_rules(self._rules_inflight)
            self._rules_inflight = None
            self._force_rules = False

    def _command(self) -> list[str]:
        from .prompt_guide import GuideReading, startup_context
        from .startup_prompt import runtime_prompt
        # 重接时传入上次的快照：个人追加要求读取失败就沿用已送达的版本，不因此结束运行
        self._startup_guide = startup_context(self.cfg, previous=getattr(self, "_startup_guide", None),
                                              include_task=self.include_task)
        if self._startup_guide.get('path'):
            self._guide_reading = GuideReading(self.cfg, self._startup_guide, self.session_id if self.resume else None)
            self._guide_reading.session_id = self.session_id
            self._startup_guide['read_plan'] = self._guide_reading.read_plan()
        rules = runtime_prompt(self.cfg, guide=self._startup_guide, include_task=self.include_task)
        self._startup_rules_digest = hashlib.sha256(rules.encode("utf-8")).hexdigest()
        prompt_file = self.run_dir / "system_prompt.md"
        prompt_file.write_text(rules + self._lifecycle_prompt(), encoding="utf-8")
        return self.execution.launch_claude(self.cfg, self.container, self._common_args(), prompt_file,
                                            self._builtin_tools(), self._game_tools(), self._credential_names(),
                                            bash_limits_ms(self.cfg), background_tasks(self.cfg))

    def _game_tools(self) -> list[str]:
        if self.prepare_only or self.chat_only:
            return ['mcp__celeste__set_effort'] + [NARRATE_TOOL]
        return GAME_TOOLS + [NARRATE_TOOL]

    def _lifecycle_prompt(self):
        from .button_prompts import notification
        if self.prepare_only:
            return '\n本次仅准备：按要求完整读取知识库、整理工作区 notes.md 后结束本轮；不调用游戏工具，不开始试玩。'
        if self.chat_only:
            return '\n' + notification('wake_chat', facts='本次为聊天阶段：' + self._workspace_notice() +
                    '不观察或操作游戏，不自行开始试玩。没有用户消息时等待。', cfg=self.cfg)
        return ''

    def _builtin_tools(self) -> list[str]:
        """容器里开放的内置工具；开放后台任务时另有停止后台命令的工具。"""
        if workspace_capabilities(self.cfg).agent_location == "container" and background_tasks(self.cfg):
            return CONTAINER_BUILTIN_TOOLS + BACKGROUND_TOOLS
        return CONTAINER_BUILTIN_TOOLS

    def _allowed_tool(self, name: str) -> bool:
        if name.startswith("mcp__celeste__"):
            return True
        if self.execution.local_files and self.execution.capabilities.builtin_tools:
            return not name.startswith("mcp__")
        return workspace_capabilities(self.cfg).builtin_tools and name in self._builtin_tools()

    def _env(self) -> dict[str, str]:
        # 去掉所有 Claude / Anthropic / MCP 相关的继承变量（例如外层 Claude Code 会话留下的推理强度、
        # 入口标记、API 密钥），只保留系统变量，再设置本项目需要的那几项。
        drop_prefixes = ("CLAUDE", "ANTHROPIC", "MCP_", "MAX_THINKING", "MAX_MCP", "DISABLE_", "OTEL_")
        env = {k: v for k, v in os.environ.items()
               if not k.upper().startswith(drop_prefixes) and k.upper() != 'CELESTE_CLAUDE_STOP_EPOCH'}
        if workspace_capabilities(self.cfg).agent_location == "container":
            # docker exec -e 名字 从这里取值传进容器，令牌与密钥不会出现在命令行里
            if self.cfg.third_party:
                env.update(self._provider_env())
            else:
                env["CLAUDE_CODE_OAUTH_TOKEN"] = self.token
            if self._native_stop_epoch:
                env['CELESTE_CLAUDE_STOP_EPOCH'] = self._native_stop_epoch
            return env
        config_dir = REPO_ROOT / "agent-home" / self.cfg.agent
        config_dir.mkdir(parents=True, exist_ok=True)
        env.update(self._provider_env() if self.cfg.third_party else {"CLAUDE_CODE_OAUTH_TOKEN": self.token})
        env.update({
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
            "MCP_TOOL_TIMEOUT": "900000",
            "MAX_MCP_OUTPUT_TOKENS": "40000",
        })
        if self.execution.local_files:
            env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
        return env

    async def run(self) -> str:
        try:
            workdir = (self.cfg.workspace_dir if self.execution.local_files and self.execution.capabilities.workspace_read
                       else self.run_dir / "agent_cwd")
            workdir.mkdir(exist_ok=True)
            if self.resume_note:
                first = self.resume_note
            else:
                first = (study_prompt(self.study, self.cfg.sim, prepare_only=self.prepare_only, cfg=self.cfg) if self.study
                         else first_play_prompt(self.cfg))
            if self.prepare_only:
                first += self._lifecycle_prompt()
            self.metrics.update(telemetry_source='claude_stream_json', chat_thread_id=self.session_id)
            if self.session is not None and not (self.chat_only or self.prepare_only or self.naming_only):
                self.metrics.track_wall_budget(self._play_budget_remaining)
            if self.paused:
                self.pause_at = time.monotonic()
                self.metrics.pause()
                self.metrics.update(status='chat_idle' if self.chat_only else 'paused')
            if self.control:
                self._restore_map_decisions()
                self.control_task = asyncio.create_task(self._controls())
                self.heartbeat_task = asyncio.create_task(self._heartbeat())
            self._start_token_worker()
            while True:
                if (note := self._effort_at_start()):
                    first = note + first
                stopped = await self._run_process(workdir, first)
                if not stopped and self.model_mismatch is not None:
                    # 服务模型被换掉：游戏保持冻结，重启换回（换不回就保持暂停）
                    first = await self._recover_model()
                    if first is None:
                        break
                    continue
                if not stopped and self.net_outage:
                    # 模型连不上：游戏保持冻结，等网络恢复后接着同一个会话
                    minutes = await self._wait_for_network()
                    if self.session.done or self.stop_requested or self.stop_reason:
                        if not self.stop_reason:
                            self.stop_reason = self.session.done_reason if self.session.done else '用户停止'
                        break
                    self.resume = True
                    self.idle_turns = 0
                    study_note = None
                    if not self.metrics.playing and self.study is not None and not self.study.ready():
                        study_note = self.study.reminder()
                    first = net_resume_prompt(minutes, chat=self.chat_only, study_note=study_note)
                    self._net_force_first = True
                    continue
                if stopped or self.quota_until is None:
                    break
                # 额度到上限：游戏保持冻结，等额度重置后接着同一个会话
                minutes = await self._wait_for_quota()
                if self.session.done or self.stop_requested:
                    self.stop_reason = self.session.done_reason if self.session.done else '用户停止'
                    break
                self.resume = True
                self.idle_turns = 0
                study_note = None
                if not self.metrics.playing and self.study is not None and not self.study.ready():
                    study_note = self.study.reminder()
                elif not self.metrics.playing and self.study is not None:
                    study_note = "知识库已经读完；整理好笔记后调用 observe 开始游玩。"
                first = resume_prompt(self.quota_reason, minutes, study_note)
        finally:
            primary = sys.exception()
            failure = primary
            try:
                self.metrics.finish_wall_budget()
            except BaseException as error:
                failure = _cleanup_failure(failure, error, '现实用时预算收尾')
            try:
                await self._finish_token_worker()
            except BaseException as error:
                failure = _cleanup_failure(failure, error, 'Token 推进收尾')
            tasks = [task for task in (self.control_task, self.heartbeat_task) if task]
            for task in tasks:
                task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            except BaseException as error:
                failure = _cleanup_failure(failure, error, '控制任务收尾')
            try:
                if self.control:
                    self.control.heartbeat(stopped=True, phase='stopped', session_id=self.session_id)
            except BaseException as error:
                failure = _cleanup_failure(failure, error, '停止状态发布')
            try:
                self.close_events()
            except BaseException as error:
                failure = _cleanup_failure(failure, error, '事件日志关闭')
            if failure is not None and failure is not primary:
                raise failure
        return self.stop_reason

    async def _run_process(self, workdir: Path, first: str) -> bool:
        """启动一个 Claude Code 进程并驱动到结束。返回 True 表示本次运行结束；False 表示因额度暂停，稍后续上。"""
        if self._native_stop_enabled:
            self._native_stop_epoch = str(uuid.uuid4())
            self._native_stop_seen = self._native_stop_pending = False
            self._native_stop_requests.clear()
            self._native_stop_hook_started.clear()
        command = self._command()
        stderr_log = None
        reader = None
        self.proc = None
        try:
            stderr_log = open(self.run_dir / "claude_stderr.log", "ab")
            self.metrics.turn_end()  # 新的 Claude Code 进程：之前没收到结果的工具调用都不算了
            self._init_checked = False
            self._turn_done.clear()
            self.proc = await asyncio.create_subprocess_exec(
                *command, cwd=str(workdir), env=self._env(),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr_log,
                limit=64 * 1024 * 1024)
            reader = asyncio.create_task(self._read_stdout())
            started = time.monotonic()
            if not await self._next_user_turn(first, opening=not self.chat_only):
                self.stop_reason = self.session.done_reason if self.session.done else (self.stop_reason or '用户停止')
                return True
            while True:
                if self.session.done and (grace := self._goal_report_grace()) is not None:
                    if grace > 0 and not reader.done() and not self._turn_done.is_set():
                        await self._wait_turn(min(grace, 1.0))
                        continue
                    self.stop_reason = self.session.done_reason
                    return True
                if self.session.done and getattr(self.session, "agent_stop", None):
                    self.stop_reason = self.session.done_reason
                    return True
                if reader.done():
                    await reader
                    if ((self.net_outage or self.quota_until is not None or self.model_mismatch is not None)
                            and not self.stop_reason):
                        return False      # 主控为等待网络 / 额度、换回模型结束了进程
                    if not self.stop_reason:
                        try:   # The exit code tells a crash from a normal exit; the stream may close first.
                            code = await asyncio.wait_for(self.proc.wait(), 3)
                        except Exception:  # noqa: BLE001
                            code = getattr(self.proc, 'returncode', None)
                        self.stop_reason = ('Claude Code 输出流已结束（' + ('进程仍在运行' if code is None else f'退出码 {code}')
                                            + f'；报错输出见 {self.run_dir / "claude_stderr.log"}）')
                        print(f'[agent] {self.stop_reason}', flush=True)
                    return True
                if not self.metrics.playing and self.study is not None:
                    # 准备阶段：不消耗现实用时预算，只受准备阶段上限约束
                    remaining = self.study.deadline() - time.monotonic()
                    if remaining <= 0:
                        if self.prepare_only:
                            self.stop_reason = '准备超时，知识库阅读未完成'
                            return True
                        self.study.force_open()
                        self.metrics.start_play()
                        print(f"[agent] 准备阶段到达上限 {self.study.minutes:g} 分钟，开始计时"
                              f"（知识库已读 {self.study.progress():.0%}）", flush=True)
                        continue
                    # 每秒复查一次：智能体在这一轮中途开始游玩时，要立即改用现实用时预算
                    if not await self._wait_turn(min(remaining, 1.0)):
                        continue
                else:
                    remaining = self._budget_remaining(started)
                    if remaining <= 0:
                        self.stop_reason = "时间预算用完"
                        return True
                    if not await self._wait_turn(min(remaining, 1.0)):
                        if self.control_task and self.control_task.done():
                            await self.control_task
                        if self.session.done and self._goal_report_grace() is None:
                            self.stop_reason = self.session.done_reason
                            return True
                        if self.stop_requested and self.stop_reason and not self.turn_active:
                            return True       # 控制台中断：这一轮已经停下
                        continue
                if (self.quota_until is not None or self.net_outage or self.model_mismatch is not None) and not self.stop_reason:
                    return False
                if reader.done():
                    self.stop_reason = self.stop_reason or "Claude Code 进程已退出"
                    return True
                self._turn_done.clear()
                self.turn_active = False
                if self.session.done:
                    self.stop_reason = self.session.done_reason
                    return True
                if self.stop_reason:
                    return True
                if self.naming_only:
                    from .save_naming import parse_name
                    self.name_result = parse_name(self.naming_reply)
                    self.stop_reason = '存档命名完成'
                    return True
                if self.prepare_only and self.study.complete():
                    self.completed_preparation = True
                    self.stop_reason = '知识库准备完成'
                    return True
                waited = not self.user_interrupted and await self._wait_for_map_decision(lambda: not reader.done())
                if waited and reader.done():
                    continue       # 等待期间 Claude Code 退出了：回到循环开头按退出处理
                self.idle_turns = (self.idle_turns + 1 if self._tool_calls_this_turn == 0
                                   and not waited and not self._open_map_requests()   # 申请还没处理：不算空转
                                   and not self.user_interrupted and not self.paused and not self.chat_only else 0)
                if self.idle_turns >= MAX_IDLE_TURNS:
                    self.stop_reason = f"连续 {MAX_IDLE_TURNS} 轮没有调用工具"
                    return True
                note = await self._switch_effort() if self.metrics.state.effort_pending else ""
                next_prompt = self._continue_turn_prompt()
                if not await self._next_user_turn(next_prompt, context=note):
                    self.stop_reason = self.session.done_reason if self.session.done else (self.stop_reason or '用户停止')
                    return True
        finally:
            primary = sys.exception()
            failure = primary
            self._native_stop_epoch = None
            if self._native_stop_enabled:
                self._native_stop_turn_allowed = False
            try:
                await self._shutdown(reader)
            except BaseException as error:
                failure = _cleanup_failure(failure, error, 'Claude 进程收尾')
            try:
                self.metrics.turn_end()
            except BaseException as error:
                failure = _cleanup_failure(failure, error, '轮次计量收尾')
            try:
                if stderr_log is not None:
                    stderr_log.close()
            except BaseException as error:
                failure = _cleanup_failure(failure, error, '错误日志关闭')
            if failure is not None and failure is not primary:
                raise failure

    def _effort_at_start(self) -> str:
        """启动（或额度等待后重启）Claude Code 之前：有待生效的推理强度就直接用它作启动参数。"""
        level = self.metrics.state.effort_pending
        if not level:
            return ""
        before = self.effort
        if level == before:
            self.metrics.request_effort(None)
            return ""
        self.metrics.effort_applied(level, via="启动参数")
        print(f"[agent] 推理强度 {before} → {level}（重启 Claude Code 时生效）", flush=True)
        from .button_prompts import notification
        return notification('effort', facts=f"推理强度已从 {before} 切换为 {level}。", cfg=self.cfg) + '\n\n'

    async def _switch_effort(self) -> str:
        """两轮之间切换推理强度：在同一个会话里发送 /effort <强度>，等 Claude Code 确认。返回给智能体的说明。"""
        level = self.metrics.state.effort_pending
        before = self.effort
        if level == before:
            self.metrics.request_effort(None)
            return ""
        self._command_reply = ""
        self._command_active = True
        self._turn_done.clear()
        try:
            await self._write(f"/effort {level}")
            finished = await self._wait_turn(60)
        finally:
            self._command_active = False
            self._turn_done.clear()
        reply = self._command_reply or ""
        m = EFFORT_OK.match(reply)
        if finished and m and m.group(1) == level:
            queued = self.metrics.state.effort_pending
            self.metrics.effort_applied(level, via="/effort")
            next_effort = self.manual_effort or (queued if queued != level else None)
            if next_effort and next_effort != level:
                self.metrics.request_effort(next_effort, '用户设置等待下一轮生效')
            print(f"[agent] 推理强度 {before} → {level}", flush=True)
            from .button_prompts import notification
            return notification('effort', facts=f"推理强度已从 {before} 切换为 {level}。", cfg=self.cfg) + '\n\n'
        self.metrics.request_effort(None)
        print(f"[agent] 推理强度切换失败（{reply[:120]!r}），保持 {before}", flush=True)
        from .button_prompts import notification
        return notification('effort', facts=f"推理强度切换没有成功，仍为 {before}。", cfg=self.cfg) + '\n\n'

    async def _wait_for_quota(self) -> float:
        """等到额度重置（再多等 2 分钟）；返回等待的分钟数。等待期间游戏冻结，现实用时不走。"""
        now = time.time()
        until = max(self.quota_until or 0.0, now + 60.0) + 120.0
        if self.cfg.quota_wait_cap_s is not None:  # 只用于测试
            until = min(until, now + self.cfg.quota_wait_cap_s)
        self.metrics.pause(until)
        self.metrics.update(thought="")
        print(f"[agent] 等待 Max 额度重置：约 {(until - now) / 60:.0f} 分钟后（{time.strftime('%H:%M', time.localtime(until))}）"
              "接着同一个会话继续；游戏保持冻结", flush=True)
        while time.time() < until:
            if self.session.done or self.stop_requested:
                break
            if self.control_task and self.control_task.done():
                await self.control_task
            await asyncio.sleep(min(.5, max(.01, until - time.time())))
        waited = self.metrics.resume()
        if self.study is not None and not self.metrics.playing:
            self.study.started += waited  # 准备阶段的上限不算等待的时间
        self.quota_until = None
        print(f"[agent] 额度等待结束（{waited / 60:.0f} 分钟），恢复智能体", flush=True)
        return waited / 60.0

    def _api_url(self) -> str:
        """探测用的模型接口地址：第三方提供方用它的接口地址，否则是 Anthropic 的接口。"""
        if self.cfg.third_party:
            return str((self.cfg.provider_info or {}).get("base_url") or "https://api.anthropic.com")
        return "https://api.anthropic.com"

    async def _probe_network(self) -> bool:
        """现在连得上模型接口吗：容器运行时在容器里探测（与 Claude Code 走同一条出站路径），容器探测不了时退回本机。"""
        url = self._api_url()
        if self.container:
            proc = None
            try:
                try:
                    proc = await asyncio.create_subprocess_exec(
                        find_docker_exe(), "exec", "-u", "agent", self.container, "python3", "-c", PROBE_SCRIPT, url,
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                    code = await asyncio.wait_for(proc.wait(), timeout=NETWORK_PROBE_S)
                    if code in (0, 3):
                        return code == 0
                except (OSError, asyncio.TimeoutError):
                    pass
            finally:
                if proc is not None and proc.returncode is None:
                    primary = sys.exception()
                    try:
                        await _kill_and_wait(proc, 'Docker 网络探测客户端')
                    except BaseException as error:
                        failure = _cleanup_failure(primary, error, 'Docker 网络探测客户端回收')
                        if failure is not primary:
                            raise failure

        def host_probe() -> bool:
            import urllib.error
            import urllib.request
            try:
                urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=10)
            except urllib.error.HTTPError:
                return True
            except Exception:  # noqa: BLE001
                return False
            return True
        return await asyncio.to_thread(host_probe)

    def _net_trouble(self, status, text: str, give_up: bool) -> None:
        """Claude Code 报告连不上模型（一次重试，或这一轮以连接错误结束）。重试次数够了或它已放弃时认定断网。"""
        if self.stop_reason or self.quota_until is not None:
            return
        if not self.turn_active or self.metrics._pause_start is not None:
            return  # A late retry notice must not revive a paused or finished turn.
        if not self.metrics._in_turn:
            # A usage sample can cross a pause/resume boundary before timing has
            # opened the next turn. Preserve token exclusion without reviving it.
            self._exclude_token_window('network_retry')
            return
        if self.net_down_since is None:
            self._exclude_token_window('network_retry')
            self.net_down_since = time.monotonic()
            print(f"[agent] 模型连不上（{status or '无响应'}：{str(text)[:80]}），Claude Code 正在重试", flush=True)
        self.metrics.network_retry_begin(f"{status or '无响应'}：{str(text)[:200]}")
        if not getattr(self.cfg, "net_wait", True):
            return
        if self.net_outage or not give_up:
            return
        self.net_outage = True
        self.net_reason = f"{status or '无响应'}：{str(text).strip()[:80]}"
        print(f"[agent] 认定模型连不上（{self.net_reason}），暂停智能体，游戏保持冻结，等网络恢复后接着同一个会话", flush=True)
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()

    def _net_ok(self) -> None:
        """收到模型的正常输出：之前的连接重试已经自己好了。"""
        if self.net_down_since is not None and not self.net_outage:
            self.metrics.network_retry_end()
            print(f"[agent] 模型连接已恢复（重试 {time.monotonic() - self.net_down_since:.0f} 秒）", flush=True)
            self.net_down_since = None
        self.net_streak = 0

    async def _wait_for_network(self) -> float:
        """等到连得上模型接口（连续两次探测成功，且至少等一段逐次加长的时间）；返回等待的分钟数。
        从第一次连不上起暂停：现实用时与思考僵直都不算这段时间，游戏保持冻结。"""
        since = self.net_down_since or time.monotonic()
        self.net_streak += 1
        min_wait = min(600.0, 30.0 * 2 ** (self.net_streak - 1))
        self.metrics.pause(status="net_wait", since=since, thinking_already_excluded=True)
        self.metrics.update(thought="")
        n = self.metrics.state.net_waits + 1
        publish(self.run_dir, f"system:net-wait:{n}:{int(time.time())}",
                f"模型连不上（{self.net_reason}）：主控暂停了智能体，游戏保持冻结，现实用时与思考僵直都停表；"
                "网络恢复后自动接着同一个会话继续。", role="system", kind="系统")
        cap = getattr(self.cfg, "net_wait_cap_s", None)
        deadline = time.monotonic() + getattr(self.cfg, "net_wait_max_h", 24.0) * 3600
        probe_every = max(0.05, float(getattr(self.cfg, "net_probe_s", 15.0)))
        started = time.monotonic()
        if cap is not None:  # 只用于测试
            min_wait = min(min_wait, cap)
        ok = 0
        while True:
            if self.session.done or self.stop_requested:
                break
            if self.control_task and self.control_task.done():
                await self.control_task
            ok = ok + 1 if await self._probe_network() else 0
            waited = time.monotonic() - started
            if ok >= 2 and waited >= min_wait:
                break
            if cap is not None and waited >= cap:
                break
            if time.monotonic() >= deadline:
                hours = getattr(self.cfg, "net_wait_max_h", 24.0)
                self.stop_reason = f"模型连续 {hours:g} 小时连不上"
                self._failure_callback(self.stop_reason, category='model_connection', outcome='failed')
                print(f"[agent] {self.stop_reason}，停止运行（之后可以用 --resume 续跑）", flush=True)
                break
            end = time.monotonic() + probe_every
            while time.monotonic() < end and not (self.session.done or self.stop_requested):
                await asyncio.sleep(min(.5, max(.01, end - time.monotonic())))
        waited = self.metrics.resume(net=True)
        if self.study is not None and not self.metrics.playing:
            self.study.started += waited  # 准备阶段的上限不算等待的时间
        self.net_outage, self.net_down_since = False, None
        if not self.stop_reason and not (self.session.done or self.stop_requested):
            print(f"[agent] 模型接口已能连上（等了 {waited / 60:.1f} 分钟），恢复智能体", flush=True)
            publish(self.run_dir, f"system:net-back:{n}:{int(time.time())}",
                    f"模型接口已恢复（暂停约 {waited / 60:.0f} 分钟），接着同一个会话继续。", role="system", kind="系统")
        return waited / 60.0

    def _budget_remaining(self, started: float) -> float:
        """现实用时预算还剩多少秒。试玩按整次运行的现实用时算（续跑接着算）；存档命名与通关后唤起的聊天会话
        从这次会话开始算——唤起时整次运行往往早已超过预算，按整次运行算会让会话一开始就被结束（与 Codex 执行器一致）。"""
        if self.naming_only or self.chat_only:
            return self.cfg.budget_seconds - (time.monotonic() - started)
        return self._play_budget_remaining()

    async def _wait_turn(self, timeout: float) -> bool:
        """等这一轮结束；超时返回 False（这一轮仍在进行）。"""
        try:
            await asyncio.wait_for(self._turn_done.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def _idle_status(self) -> str:
        return "thinking" if (self.metrics.playing or self.metrics.kb_done) else "studying"

    async def _write(self, text: str) -> None:
        message = {"type": "user", "message": {"role": "user", "content": text}}
        self.proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    def _notes_window(self):
        # Claude Code 报告的是模型的最大上下文；实际传了数值压缩窗口时按两者中较小的算，
        # 否则窗口小于报告值（例如节省上下文的 500000）时，百分比提醒在压缩前永远到不了阈值。
        windows = [w for w in (super()._notes_window(), compact_budget(self.cfg)) if w]
        return min(windows) if windows else None

    async def _send(self, text: str) -> None:
        self.turns += 1
        self.turn_id = str(self.turns)
        self.user_interrupted = False
        self.turn_active = True
        self.turn_done.clear()
        self._tool_calls_this_turn = 0
        self._native_stop_seen = False
        self._native_stop_turn_allowed = True
        self._begin_tool_count()
        self._rules_inflight = None
        digest = self._startup_rules_digest
        if digest and (self._force_rules or digest != self._rules_digest):
            # Append to the selected message so user input cannot displace updated rules on resume.
            if self.resume:
                from .prompting import current_rules_note
                text += current_rules_note(self.cfg, guide=self._startup_guide, include_task=self.include_task)
            self._rules_inflight = digest
        offered_notes = self.note_reminders.peek()
        text += ('\n\n' + '\n'.join(value for _, value in offered_notes) if offered_notes else '')
        await self._write(text)
        if self._guide_reading is None:
            self._confirm_current_rules()  # Inline-only host sessions retain the existing delivery convention.
        self.note_reminders.acknowledge(offered_notes)
        self._begin_model_turn(runtime="claude")
        self.metrics.update(status=self._idle_status())

    async def _shutdown(self, reader: asyncio.Task | None) -> None:
        failure = None
        try:
            if self.proc is not None:
                await self._shutdown_process()
        except BaseException as error:
            failure = _cleanup_failure(failure, error, 'Claude 子进程关闭')
        try:
            if self.proc is not None and self.container:
                # Preserve the existing container/user ownership policy.
                kill = None
                try:
                    kill = await asyncio.create_subprocess_exec(
                        find_docker_exe(), "exec", self.container, "sh", "-c",
                        'pkill -KILL -u agent; status=$?; '
                        'if [ "$status" -eq 1 ]; then exit 0; fi; exit "$status"',
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                    code = await asyncio.wait_for(kill.wait(), timeout=DOCKER_CLEANUP_S)
                    # Only the remote shell normalizes pkill's no-match status.
                    # An outer Docker=1 can be a daemon/exec failure, not success.
                    if code != 0:
                        raise RuntimeError(f'容器进程清理未确认，Docker 返回 {code}')
                finally:
                    if kill is not None and kill.returncode is None:
                        primary = sys.exception()
                        try:
                            await _kill_and_wait(kill, 'Docker 清理客户端')
                        except BaseException as error:
                            cleanup = _cleanup_failure(primary, error, 'Docker 清理客户端回收')
                            if cleanup is not primary:
                                raise cleanup
        except BaseException as error:
            failure = _cleanup_failure(failure, error, '容器进程清理')
        try:
            if reader is not None:
                reader.cancel()
                try:
                    done, pending = await asyncio.wait({reader}, timeout=READER_CLOSE_S)
                except asyncio.CancelledError as error:
                    failure = _cleanup_failure(failure, error, 'Claude 输出读取任务回收')
                    done, pending = await asyncio.wait({reader}, timeout=READER_CLOSE_S)
                if pending:
                    raise RuntimeError('Claude 输出读取任务取消后仍未确认退出')
                if not reader.cancelled() and reader.exception() is not None:
                    raise reader.exception()
        except BaseException as error:
            failure = _cleanup_failure(failure, error, 'Claude 输出读取任务回收')
        if failure is not None:
            raise failure

    async def _shutdown_process(self) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=PROCESS_GRACE_S)
            except asyncio.TimeoutError:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=PROCESS_TERMINATE_S)
                except asyncio.TimeoutError:
                    pass  # Force termination and confirm it in the same finally.
        finally:
            if proc.returncode is None:
                primary = sys.exception()
                try:
                    await _kill_and_wait(proc, 'Claude 子进程')
                except BaseException as error:
                    failure = _cleanup_failure(primary, error, 'Claude 子进程退出确认')
                    if failure is not primary:
                        raise failure

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                self._turn_done.set()
                return
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get('type') == 'system' and event.get('subtype') in {'hook_started', 'hook_progress', 'hook_response'}:
                self._native_stop_event(event)
                continue
            if event.get('type') == 'stream_event':
                from .output_usage import partial_usage_event
                event = partial_usage_event(event)
                if event is None:
                    continue
            # 本机运行目录里的完整事件记录保留思考正文，供复盘（runs\evscan.py 等）；它不进 HUD 的会话列表
            self._events.write(json.dumps(_strip_images(event), ensure_ascii=False) + "\n")
            self._events.flush()
            self._handle(event)

    def _quota_hit(self, names: str, until: float | None, text: str) -> None:
        """额度用完（或到了 --max-usage）：等得起就暂停等重置，否则结束本次运行。"""
        if self.stop_reason or self.quota_until is not None:
            return
        if self.cfg.quota_wait and until and until - time.time() <= self.cfg.quota_wait_max_h * 3600:
            # 结束这个进程，游戏保持冻结，等额度重置后接着同一个会话（见 run）
            self.quota_until = until
            self.quota_reason = f"Max 额度的{names}用到了上限"
            print(f"[agent] {text}，暂停智能体，等{names}重置"
                  f"（{time.strftime('%m-%d %H:%M', time.localtime(until))}）", flush=True)
        else:
            # 关闭了等待、不知道何时重置，或要等太久：结束本次运行（之后可以用 --resume 续跑）
            self.stop_reason = text
            print(f"[agent] {self.stop_reason}，停止运行", flush=True)
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()

    def _quota_from_text(self, text: str) -> None:
        """没收到 rejected 限额事件、只看到"额度用完"提示时的后备：重置时刻取提示里的时间戳，
        否则取最近一次限额事件里用量最高的窗口的重置时刻，都没有就 30 分钟后再试。"""
        if self.stop_reason or self.quota_until is not None:
            return
        now = time.time()
        m = re.search(r"\|(\d{10})", text)
        until = float(m.group(1)) if m else None
        if until is None and self._windows:
            name, win = max(self._windows.items(), key=lambda kv: kv[1].get("utilization") or 0)
            if win.get("resetsAt") and float(win["resetsAt"]) > now:
                until = float(win["resetsAt"])
        until = max(until or now + 1800, now + 300)
        self._quota_hit("用量窗口", until, f"Max 额度用完（{text.strip()[:80]}）")

    def _handle(self, event: dict) -> None:
        etype = event.get("type")
        subtype = event.get("subtype")
        if etype == 'stream_event':
            if not self._command_active:
                raw = event.get('event') or {}
                if raw.get('type') == 'message_start':
                    if self._native_stop_pending:
                        self._native_stop_pending = False
                        self._native_stop_turn_allowed = (
                            not self.paused and not self.user_interrupted
                            and not any(not row.get('next_turn') for row in self.pending_messages)
                            and not self.resume_notice and not self.metrics.state.effort_pending
                            and self._play_can_start_turn() and not self._native_wall_budget_expired())
                        self.turns += 1
                        self.turn_id = str(self.turns)
                        self._tool_calls_this_turn = 0
                        self._begin_tool_count()
                        # The aggregate result still belongs to this original stdin input.
                        self.metrics.turn_acknowledged(self.turn_id)
                    self._check_reply_model(event, raw.get('message') or {})
                    if (raw.get('message') or {}).get('model') != '<synthetic>':
                        self._net_ok()
                self.usage_tracker.partial(event)
        elif etype == 'control_response':
            response = event.get('response') or {}
            future = self._interrupt_responses.get(response.get('request_id'))
            if future and not future.done():
                if response.get('subtype') == 'error':
                    future.set_exception(RuntimeError(response.get('error', 'interrupt failed')))
                else:
                    future.set_result(response)
        elif etype == "system" and subtype == "init":
            if event.get("model"):
                changed = event["model"] != self.metrics.state.model
                self.metrics.update(model=event["model"], **({"context_window": None} if changed else {}))
                self._expect_model(event["model"])
            # 每轮开始都会输出一次 init：每次都核对工具列表，只在第一次打印
            tools = event.get("tools") or []
            unexpected = [t for t in tools if not self._allowed_tool(t)]
            servers = {s.get("name"): s.get("status") for s in event.get("mcp_servers") or []}
            if not self._init_checked:
                print(f"[agent] model={event.get('model')} tools={tools} mcp={servers}", flush=True)
            self._init_checked = True
            # 挂起续跑：原会话已经接上（--resume 找不到会话时不会输出 init），原运行不再保留存档槽
            parked_source = getattr(self.cfg, '_parked_source', None)
            if parked_source and self.resume and not self._parked_marked:
                from .parked_run import mark_resumed
                mark_resumed(parked_source, self.run_dir)
                self._parked_marked = True
            if unexpected:
                print(f"[agent] 发现不应开放的工具 {unexpected}，立即停止", flush=True)
                self.stop_reason = f"隔离检查失败：{unexpected}"
                self.proc.terminate()
        elif etype == "system" and subtype == "informational":
            # 例如 "Opus 5.5's safeguards stopped the response above · continuing once with that noted"：
            # 紧接着的回复常常换了模型，记下来写进拦下时的说明
            self._model_notice = str(event.get("content") or "")[:200]
            print(f"[agent] Claude Code 提示：{self._model_notice}", flush=True)
        elif etype == "system" and subtype == "status":
            if event.get("status") == "compacting":
                self._public_compaction(self.metrics.state.compactions)
                print("[agent] 上下文压缩中……", flush=True)
        elif etype == "system" and subtype == "api_retry":
            print(f"[agent] API 重试：{event.get('error')} status={event.get('error_status')} attempt={event.get('attempt')}", flush=True)
            if network_error(event.get("error_status"), event.get("error")):
                attempt = event.get("attempt") or 0
                self._net_trouble(event.get("error_status"), str(event.get("error") or ""),
                                  give_up=attempt >= getattr(self.cfg, "net_retry_attempts", 4))
            # 认证失败不会自己好：Claude Code 会按退避重试 10 次（约 3 分钟），连续两次 401 就直接停下
            if event.get("error_status") == 401 and (event.get("attempt") or 0) >= 2 and not self.stop_reason:
                who = (self.cfg.provider_info or {}).get("label") or self.cfg.provider
                self.stop_reason = (f"{who} 认证失败（401）：检查 API 密钥" if self.cfg.third_party
                                    else "认证失败（401）：检查 .env 里的 CLAUDE_CODE_OAUTH_TOKEN")
                print(f"[agent] {self.stop_reason}，停止运行", flush=True)
                if self.proc and self.proc.returncode is None:
                    self.proc.terminate()
        elif etype == "system" and subtype == "compact_boundary":
            # 历史编号与"正在压缩"那一条相同（压缩次数此时还没加一），完成时替换它；笔记提醒仍按 uuid 去重
            self._public_compaction(self.metrics.state.compactions, completed=True,
                                    reminder_key=event.get("uuid") or event.get("id") or self.metrics.state.compactions)
            meta = event.get("compact_metadata") or {}
            self.metrics.add(compactions=1, compact_s=(meta.get("duration_ms") or 0) / 1000)
            print(f"[agent] 压缩完成（{meta.get('trigger')}）：{meta.get('pre_tokens')} → {meta.get('post_tokens')} token，"
                  f"用时 {(meta.get('duration_ms') or 0) / 1000:.1f} 秒", flush=True)
        elif etype == "assistant":
            message = event.get("message") or {}
            if self._command_active:
                return  # /effort 等主控命令的回复，不是模型输出
            self._check_reply_model(event, message)
            if message.get("model") != "<synthetic>" and not event.get("error"):
                self._net_ok()
            if event.get("error") == "rate_limit" or message.get("model") == "<synthetic>":
                text = " ".join(b.get("text", "") for b in message.get("content") or [] if b.get("type") == "text")
                if event.get("error") == "rate_limit" or LIMIT_TEXT.search(text):
                    self._quota_from_text(text)
            usage = message.get("usage") or {}
            context = (usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
                       + usage.get("cache_creation_input_tokens", 0))
            if context:
                self.metrics.update(context_tokens=context)
                self._notes_usage()
            for index, block in enumerate(message.get("content") or []):
                if block.get("type") == "tool_use":
                    self.metrics.add(tool_calls=1)
                    self._count_waiting_tool(block.get("name"))
                if block.get('type') == 'text' and block.get('text'):
                    if self.naming_only:
                        self.naming_reply = block['text']
                    self._public_message(str(message.get('id') or uuid.uuid4()) + ":" + str(index), block['text'])
                if block.get("type") == "tool_use" and block.get("name") == NARRATE_TOOL:
                    self._tool_calls_this_turn += 1     # 只换 HUD 上的解说：算思考时间，不显示在"调用工具"一栏
                    continue
                if block.get("type") == "tool_use":
                    self._tool_calls_this_turn += 1
                    # 工具时间从这里开始，到对应的 tool_result 为止（见 metrics.py）
                    self.metrics.tool_begin(str(block.get("id")), str(block.get("name", "")).startswith("mcp__celeste__"),
                                            tool_label(str(block.get("name", "")), block.get("input")))
                    if self.playback is not None:
                        self.playback.note_tool_use(message.get("id"), str(block.get("id")), str(block.get("name", "")),
                                                    block.get("input"))
        elif etype == "user":
            self.note_reminders.observe_file()
            content = (event.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    self.metrics.tool_end(str(block.get("tool_use_id")))
                    if self.playback is not None:
                        self.playback.note_tool_result(str(block.get("tool_use_id")))
                    result = event.get('tool_use_result')
                    if self._guide_reading is not None and isinstance(result, dict) and not block.get('is_error'):
                        file = result.get('file')
                        if isinstance(file, dict):
                            self._guide_reading.note_result({**file, 'filePath': self.execution.journal_path(
                                self.cfg, file.get('filePath'))})
            if self.study is None or self.study.finished is not None:
                return
            if self.study.note_result(event, normalize=lambda path: self.execution.journal_path(self.cfg, path)):
                print(f"[agent] 知识库已读完：{len(self.study.files)} 个文件，"
                      f"用时 {self.study.finished - self.study.started:.0f} 秒", flush=True)
                self.metrics.update(kb_progress=round(self.study.progress(), 4))
                self.metrics.kb_finished()
                return
            self.metrics.update(kb_progress=round(self.study.progress(), 4))
        elif etype == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            windows = info.get("unifiedWindows") or {}
            self._windows.update({k: v for k, v in windows.items() if isinstance(v, dict)})
            five = (windows.get("five_hour") or {}).get("utilization")
            seven = (windows.get("seven_day") or {}).get("utilization")
            self.metrics.update(usage_5h=five, usage_7d=seven,
                                usage_resets_at=(windows.get("five_hour") or {}).get("resetsAt"))
            limit = self.cfg.max_usage  # 默认 None：不提前暂停，用到额度真正用完
            over = []  # 到了上限的窗口：(名称, 重置时刻)
            if limit and five is not None and five >= limit:
                over.append(("5 小时窗口", (windows.get("five_hour") or {}).get("resetsAt")))
            if limit and seven is not None and seven >= limit:
                over.append(("7 天窗口", (windows.get("seven_day") or {}).get("resetsAt")))
            if not over and info.get("status") == "rejected":
                kind = {"five_hour": "5 小时窗口", "seven_day": "7 天窗口"}.get(info.get("rateLimitType"), "用量窗口")
                over.append((kind, info.get("resetsAt")))
            if over:
                names = "、".join(name for name, _ in over)
                resets = [float(r) for _, r in over if r]
                until = max(resets) if len(resets) == len(over) else None
                usage = f"5 小时 {five}，7 天 {seven}"
                text = (f"Max 用量达到设定的上限 {limit:.0%}（{usage}）" if limit and info.get("status") != "rejected"
                        else f"Max 额度用完（{names}；{usage}）")
                self._quota_hit(names, until, text)
            if info.get("status") not in (None, "allowed", "allowed_warning"):
                print(f"[agent] 用量限制：{info}", flush=True)
        elif etype == "result" and (self._command_active or EFFORT_OK.match(str(event.get("result") or ""))):
            # 主控发出的 /effort 命令执行完（超时之后才到的确认也在这里吃掉，不当作智能体的一轮）
            self._command_reply = str(event.get("result") or "")
            if self._command_active:
                self._turn_done.set()
        elif etype == "result":
            self._native_stop_pending = False
            if (self._native_stop_enabled and not self._native_stop_seen and not self.paused
                    and self.metrics.playing and subtype == 'success' and not event.get('is_error')
                    and self._play_can_start_turn()):
                self._agent_pause('Claude 托管 Stop 钩子没有连上主控，请核对分支容器镜像后继续。',
                                  kind='error', category='external_dependency')
            if self._guide_reading is not None and subtype == 'success' and not event.get('is_error'):
                self._confirm_current_rules()
                self._guide_reading.confirm_scope()
            model_usage = event.get('modelUsage') or {}
            selected = model_usage.get(self.metrics.state.model)
            if selected is None and len(model_usage) == 1:
                selected = next(iter(model_usage.values()))
            window = selected.get('contextWindow') if isinstance(selected, dict) else None
            if type(window) is int and window > 0:
                self.metrics.update(context_window=window)
            if self.naming_only and event.get('result'):
                self.naming_reply = event['result']
            if event.get("is_error") and LIMIT_TEXT.search(str(event.get("result") or "")):
                self._quota_from_text(str(event.get("result")))
            elif event.get("is_error") and API_ERROR.search(str(event.get("result") or "")):
                result_text = str(event.get("result") or "")
                code = re.search(r"\b([45]\d\d)\b", result_text)
                status = int(code.group(1)) if code else None
                if network_error(status, result_text):
                    self._net_trouble(status, result_text, give_up=True)
            usage = event.get("usage") or {}
            self.usage_tracker.result(event)
            print(f"[agent] 第 {self.turns} 轮结束：{subtype} is_error={event.get('is_error')} "
                  f"输出 {usage.get('output_tokens', 0)} token", flush=True)
            self._end_model_turn()
            self._turn_done.set()
