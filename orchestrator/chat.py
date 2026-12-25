"""试玩结束后按需唤起原 agent 会话，仅聊天，不建立游戏桥接或录制连接。

具备工作区工具通道时，始终可以读写文件和运行程序，不需要 --allow-programs。
--allow-programs 保留为兼容参数。--sim：Claude 执行器挂载只读模拟器（/sim），以保存快照做离线验证，仍不连接游戏；
Codex 的模拟能力仅用于试玩（主控私有），--sim 在聊天入口明确拒绝。
章节中途显式中断、游戏保持冻结的运行也能这样唤起（例如暂停去改搜索程序），聊完再 --resume 接着玩。
--fresh-session：接班会话——同一个智能体、同一个工作区与容器里开一个全新的会话（不带原会话的上下文），
新建一个运行目录记下它；之后 --resume <新目录> 续跑就接着这个新会话。原运行目录不动。"""
import argparse
import asyncio
import json
import shutil
import sys
import time
import uuid
from pathlib import Path

from .lifecycle import host_runner
from .runtimes import runtime, config_from_state
from .container import ensure_container
from .metrics import Metrics
from .execution import execution_environment, workspace_capabilities
from .control import control_database
from .session_store import load_json, write_json
from . import run_log


def _can_wake_after_play(summary):
    return (summary.get("completed") is True or summary.get("user_stopped") is True
            or (summary.get("parked") is True and summary.get("game_released") is True)
            or (summary.get("status") in ("done", "stopped") and summary.get("game_released") is True
                and not summary.get("retained_for_resume") and not summary.get("error"))
            or bool((summary.get("goal") or {}).get("completion_report")))


def can_wake(directory, *, state=None):
    if directory is None:
        return False
    try:
        if state is None:
            state = load_json(directory / "run_state.json")
        runtime(state.get("engine"))
        if state.get("session_kind") == "ready":
            preparation = json.loads((directory / "prepare_summary.json").read_text(encoding="utf-8"))
            return (bool(state.get("session_id"))
                    and preparation.get('engine', 'codex') == state['engine']
                    and preparation.get('provider', 'codex') == state.get('provider', 'codex' if state['engine']=='codex' else 'anthropic')
                    and preparation.get("kb_study", {}).get("complete") is True
                    and not preparation.get("quick_check") and preparation.get("success") is not False)
        summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
        return bool(state.get("session_id")) and _can_wake_after_play(summary)
    except (OSError, ValueError):
        return False


def can_wake_frozen(directory):
    """章节中途中断、游戏保持冻结（summary 的 game_released 为 False）且未通关的运行。

    这种运行之后要 --resume 接着玩；中间允许唤起聊天或整理工作区（不碰游戏、不碰录像）。
    会话管理（新建、切换会话）仍按 can_wake，要先停止试玩、保存录像。"""
    if directory is None:
        return False
    try:
        state = load_json(directory / "run_state.json")
        runtime(state.get("engine"))
        summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
        return (bool(state.get("session_id")) and summary.get("game_released") is False
                and summary.get("completed") is not True)
    except (OSError, ValueError):
        return False


def successor_run(directory):
    """接班会话的运行目录：复制原运行的设置（run_state）、统计（metrics）与总结（summary 等），换上新的会话编号，
    并标记 session_pending（会话还没真正开始：第一次聊天用新会话开头，之后才按编号接续）。返回新目录。"""
    directory = Path(directory)
    state = load_json(directory / "run_state.json")
    if state.get("session_kind") == "ready":
        raise ValueError("已准备、尚未开始的会话不需要接班")
    from .action_policy import permissions_from_state
    from .control import RunControl
    preference = RunControl(directory).action_permissions_preference() if control_database(directory).exists() else None
    state['action_permissions'] = permissions_from_state(state, preference).snapshot()
    detour = RunControl(directory).detour_preference() if control_database(directory).exists() else None
    if detour is not None:
        state['allow_detour'] = detour
    from .recording import Recorder
    summary = load_json(directory / 'summary.json') if (directory / 'summary.json').exists() else {}
    recording = Recorder.saved_session(directory) if summary.get('game_released') is False else None
    checkpoint = None
    if state.get('play_scope') == 'map_task' or state.get('map_task') is not None:
        from .map_task import read_checkpoint, resume_spec
        checkpoint = read_checkpoint(directory, state.get('map_task'), required=True)
        state['map_task'] = checkpoint['spec'] = resume_spec(checkpoint)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target, number = directory.parent / stamp, 1
    while target.exists():
        number += 1
        target = directory.parent / f"{stamp}-{number}"
    target.mkdir(parents=True)
    if recording:
        Recorder.link_saved(recording, target)
    if checkpoint is not None:
        write_json(target / 'map_task.json', checkpoint, indent=2)
        if (directory / 'campaign_catalog.json').is_file():
            shutil.copy2(directory / 'campaign_catalog.json', target / 'campaign_catalog.json')
    for name in ("metrics.json", "summary.json", "goal.json", "sim_energy.json"):
        if (directory / name).exists():
            shutil.copy2(directory / name, target / name)
    # 统计里属于原会话的几项从零算（新会话没有压缩过、上下文是空的）；现实用时、决策、死亡等累计项照旧
    if (target / "metrics.json").exists():
        metrics = json.loads((target / "metrics.json").read_text(encoding="utf-8"))
        metrics.update(compactions=0, compact_s=0.0, context_tokens=0)
        (target / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    state.update(session_id=str(uuid.uuid4()), session_pending=True, resumed_from=str(directory),
                 fresh_session_from=state.get("session_id"))
    state.pop("session_name", None)
    write_json(target / "run_state.json", state, indent=2)
    return target


def _clear_pending(directory):
    path = Path(directory) / "run_state.json"
    state = load_json(path)
    if state.pop("session_pending", None) is not None:
        write_json(path, state, indent=2)


async def chat(directory, name_request=None, allow_programs=False, sim=False, fresh_session=False):
    if name_request and sim:
        raise ValueError('存档命名不挂载离线模拟器')
    if sim:
        try:
            engine = load_json(Path(directory) / "run_state.json").get("engine", "claude")
        except (OSError, ValueError, AttributeError):
            engine = None                # 读不出来：后面的检查会报告
        if engine == 'codex':
            raise ValueError('Codex 的模拟器是试玩中的可选主控能力，聊天阶段不能调用')
    if name_request and fresh_session:
        raise ValueError('存档命名不开接班会话')
    if not (can_wake(directory) or (not name_request and can_wake_frozen(directory))):
        raise ValueError("只能唤起已准备、试玩已结束，或中断后保持冻结的会话")
    if fresh_session:
        directory = successor_run(directory)
    run_log.attach(directory)
    if fresh_session:
        print(f"[chat] 接班会话：新运行目录 {directory}（之后用 --resume 这个目录续跑）", flush=True)
    state = load_json(directory / "run_state.json")
    pending = bool(state.get("session_pending"))
    if name_request and state.get('session_kind') != 'ready':
        raise ValueError('自动取名仅用于准备完成、尚未开始的新试玩')
    previous = json.loads((directory / "metrics.json").read_text(encoding="utf-8"))
    cfg = config_from_state(state, previous)
    from .profiles import activate
    activate(cfg.profile)          # 与原运行相同的配置（提示词修改、个人追加要求）
    capabilities = workspace_capabilities(cfg)
    capabilities.validate(programs=capabilities.programs)
    if sim and not capabilities.programs:
        raise ValueError('离线模拟器需要工作区程序执行通道')
    # 与原运行相同的游玩模式与可调参数（提示词按模式生成；探索模式的程序时长等跟原运行一致）
    from .modes import MODE_OF_KNOWLEDGE
    from .tuning import apply
    cfg.mode = state.get("mode") or MODE_OF_KNOWLEDGE.get(cfg.knowledge_profile, cfg.mode)
    cfg.sim_assist = bool(state.get("sim_assist")) and cfg.mode == "explore"
    apply(cfg, state.get("tuning") or {})
    # 提示词的其他开关也按原运行：仅录制解说、思考僵直、碰撞图、节省上下文（原来没带上，唤起的会话看到的规则与试玩时不同）
    cfg.stiffness = bool(state.get("stiffness")) and cfg.mode == "explore"
    cfg.token_drift = bool(state.get("token_drift", False)) and cfg.mode == "explore"
    cfg.formal_thought = bool(state.get("formal_thought"))
    cfg.collision_image = state.get("collision_image")
    cfg.save_context = bool(state.get("save_context"))
    cfg.autocompact = state.get("autocompact") or None    # 原运行显式设的压缩窗口（没设过的按模型档案等取默认）
    cfg.host_memory_limit_gb = state.get("host_memory_limit_gb")   # 本机内存上限与提醒沿用原运行（聊天时程序同样占内存）
    if capabilities.needs_container:          # 参考工作区（/ref）沿用原运行，容器挂载不变
        from .ref_workspace import resolve as resolve_references
        cfg.ref_workspaces = resolve_references(cfg, state.get("ref_workspaces") or [])
    runtime(cfg.engine).token(cfg)
    from .control import RunControl
    control = RunControl(directory)
    if state.get('session_kind') != 'ready':
        summary_path = directory / 'summary.json'
        summary = load_json(summary_path)
        if (summary.get('game_released') is not False and not summary.get('retained_for_resume')
                and _can_wake_after_play(summary)):
            control.close_play_queue_for_chat(summary.get('written_wall') or summary_path.stat().st_mtime)
    cfg.cutscene_mode=control.cutscene_preference() or state.get('cutscene_mode','auto')
    cfg.sim, cfg.live, cfg.chapters = bool(sim), True, []   # 只有 Claude 能走到这里带 sim：挂 /sim
    # 原运行由主控代跑 /sim（中继）时，聊天带 --sim 也开同一个中继：容器挂载与试玩相同（不重建），
    # 走 /sim/endpoint 的中继客户端在聊天里照常可用；聊天里的推演不计入试玩的模拟统计，也不画规划回放。
    cfg.sim_relay = bool(sim and state.get('sim_relay') is True and capabilities.needs_container and capabilities.programs
                         and not cfg.pause_limit and (cfg.sim_dir / 'sim.py').is_file())
    if name_request:
        cfg.max_minutes = 3
    if capabilities.needs_container:
        from .kb_access import prepare_view
        prepare_view(cfg)
    environment = execution_environment(cfg)
    container = await asyncio.to_thread(environment.prepare, cfg, provision=lambda settings, _: ensure_container(settings))
    metrics = Metrics(directory / "metrics.json", cfg.agent, cfg.model, cfg.effort, cfg.budget_seconds)
    metrics.restore(previous, str(directory))
    relay = None
    try:
        if cfg.sim_relay:
            from types import SimpleNamespace
            from .sim_relay import SimRelay
            relay = SimRelay(SimpleNamespace(cfg=cfg, run_dir=directory, metrics=None, playback=None))
            await asyncio.to_thread(relay.start)
            print('[chat] 已开启主控模拟中继（/sim/endpoint），聊天里的推演不计入试玩统计', flush=True)
        async with host_runner(cfg, directory, metrics, container, session_id=state['session_id'],
                               resume=not pending, chat_only=True, naming_only=bool(name_request),
                               include_task=cfg.map_task is None) as runner:
            runner.ready_to_play = state.get('session_kind') == 'ready'
            naming_action = None
            if name_request:
                from .save_naming import name_prompt
                naming_action = runner.control.enqueue('message', name_prompt())
            try:
                await runner.run()
            finally:
                if naming_action is not None:
                    primary = sys.exception()
                    try:
                        runner.control.cancel_queued(naming_action, '取名会话已退出，未提交取名请求')
                    except Exception as cleanup:
                        if primary is None:
                            raise
                        primary.add_note(f'清除未提交的取名请求失败：{cleanup}')
                if pending and getattr(runner, 'turns', 0):
                    _clear_pending(directory)   # 新会话已经开始：之后按编号接续
            if name_request:
                if not runner.name_result:
                    raise ValueError('会话没有完成存档命名')
                result = directory / 'save_name_result.json'
                temporary = result.with_suffix('.tmp')
                temporary.write_text(json.dumps({'request_id': name_request, 'name': runner.name_result}, ensure_ascii=False), encoding='utf-8')
                temporary.replace(result)
    finally:
        try:
            if relay is not None:
                await asyncio.to_thread(relay.close)
        finally:
            metrics.update(status="done")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True, type=Path)
    parser.add_argument('--name-save', help=argparse.SUPPRESS)
    parser.add_argument("--allow-programs", action="store_true",
                        help="兼容旧命令；工作区工具通道始终允许程序运行，无需此开关")
    parser.add_argument('--sim', action='store_true',
                        help='Claude 执行器：挂载只读模拟器，以保存快照做离线验证，不连接游戏；Codex 聊天阶段不开放模拟能力，使用时明确报错')
    parser.add_argument('--fresh-session', action='store_true',
                        help='接班会话：同一工作区与容器里开一个全新的会话，新建运行目录记下它，之后 --resume 新目录续跑')
    args = parser.parse_args()
    try:
        state = load_json(args.run / "run_state.json")
    except (OSError, ValueError):
        state = {}                       # 读不出来的运行由 chat() 报告
    if state.get("agent"):
        from .game_process import hold_agent_label
        try:
            hold_agent_label(state["agent"], state.get("knowledge_profile") == "explore")
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from None
    try:
        asyncio.run(chat(args.run.resolve(), args.name_save, args.allow_programs, args.sim, args.fresh_session))
    except BaseException as exc:
        directory = run_log.current_directory()   # Refusals before the session starts stay in the console log.
        if run_log.record_crash(directory, exc):
            print(f"[chat] 聊天主控因异常退出，完整异常链见 {directory / run_log.ERROR_NAME}", flush=True)
        raise


if __name__ == "__main__":
    run_log.install()
    main()
