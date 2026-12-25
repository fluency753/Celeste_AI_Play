"""只准备独立 agent 的知识库与 HUD，不连接游戏、不改变当前存档或关卡。"""
from __future__ import annotations

import argparse
import asyncio
import json
import hashlib
import sys
from datetime import datetime
from pathlib import Path

from . import profiles
from .lifecycle import host_runner
from .runtimes import RUNTIMES, runtime
from .config import REPO_ROOT, RunConfig
from .container import ensure_container
from .execution import ENVIRONMENTS, execution_environment
from .codex_container import CodexLoginRequired
from .kb_study import KbStudy
from .kb_layout import study_identity
from .workspace_setup import install_game_helpers
from .live import LiveStatus
from .metrics import Metrics
from . import run_log
from overlay.server import start_in_thread


async def prepare(args):
    profile = getattr(args, 'profile', None)
    try:
        if profile is None:
            return await _prepare(args, None)
        with profiles.using(profile):
            return await _prepare(args, profile)
    except BaseException as exc:
        if run_log.record_crash(getattr(args, 'prepare_directory', None), exc):
            print(f"[prepare] 准备因异常退出，完整异常链见 {args.prepare_directory / run_log.ERROR_NAME}", flush=True)
        raise


async def _prepare(args, profile):
    adapter = runtime(args.engine)
    cfg = RunConfig(agent=args.agent or args.engine+'-agent', save="", model=args.model, effort=args.effort,
                    knowledge_profile=args.knowledge, mode='explore' if args.knowledge == 'explore' else 'speedrun',
                    sim=False, sim_assist=False,
                    live=True, max_minutes=args.max_minutes)
    cfg.environment = getattr(args, 'environment', None)
    adapter.configure(cfg, args.provider)
    environment = execution_environment(cfg)
    if cfg.environment:
        cfg.runtime = environment.capabilities.agent_location
    from .sim_mode import preparation_sim
    cfg.sim = preparation_sim(cfg, getattr(args, 'sim', None))
    cfg.codex_player_login = getattr(args, 'codex_player_login', False) and cfg.engine == 'codex'
    profile_state = {}
    if profile is not None:
        cfg.profile = profile
        cfg.kb_overlay = profiles.kb_overlay_for(profile)
        permissions = profiles.kb_permissions(profile)
        cfg.kb_deny = permissions['kb_deny'][cfg.mode]
        cfg.kb_allow = permissions['kb_allow'].get(cfg.mode, [])
        cfg.kb_required = permissions['kb_required'][cfg.mode]
        profile_state = {'profile': profile, 'kb_deny': cfg.kb_deny, 'kb_allow': cfg.kb_allow, 'kb_required': cfg.kb_required}
    cfg.model, cfg.effort = await asyncio.to_thread(adapter.resolve, cfg.model, cfg.effort, cfg.provider)
    adapter.token(cfg)  # Fail before creating containers or changing the selected session.
    cfg.mcp_port = getattr(args, 'mcp_port', cfg.mcp_port)
    directory = Path(args.output).resolve() if args.output else REPO_ROOT / "runs" / cfg.agent / datetime.now().strftime("%Y%m%d-%H%M%S")
    if (directory/'prepare_summary.json').exists():
        raise ValueError('准备目录已有结果，请选择新的输出目录。')
    directory.mkdir(parents=True, exist_ok=True)
    args.prepare_directory = directory
    run_log.attach(directory)
    print(f"[{cfg.engine}] 准备日志：{directory}", flush=True)
    container = await asyncio.to_thread(environment.prepare, cfg, provision=lambda settings, _: ensure_container(settings))
    game = cfg.workspace_dir / "game"
    game.mkdir(parents=True, exist_ok=True)
    install_game_helpers(cfg.workspace_dir)
    from .sim_mode import sim_readme
    study = KbStudy(cfg.kb_dir, cfg.max_minutes, sim_readme(cfg), required=cfg.kb_required)
    if args.quick_check:
        # 联调仅检查索引文件；不能把联调结果记成全库已读。
        study.files = ["README.md"]
        study.total = {"README.md": len((cfg.kb_dir / 'README.md').read_text(encoding='utf-8').splitlines())}
        study.read = {"README.md": set()}
    metrics = Metrics(directory / "metrics.json", cfg.agent, cfg.model, cfg.effort,
                      cfg.budget_seconds, study=True)
    metrics.update(telemetry_source=adapter.telemetry_source, live=True, tool_calls=0)
    if not args.hud_managed:
        start_in_thread(args.hud_port, pinned=directory)
    print(f"[{cfg.engine}] 独立 HUD：http://127.0.0.1:{args.hud_port}/hud（游戏保持原样）", flush=True)
    live = LiveStatus(game / "hud_status.json", metrics).start()
    reason = "中断"
    login_required = None
    try:
        async with host_runner(cfg, directory, metrics, container, study, prepare_only=True) as runner:
            if args.fast is not None and adapter.fast:
                runner.fast_mode = args.fast == 'on'
            try:
                reason = await runner.run()
            except CodexLoginRequired as exc:
                reason = str(exc)
                login_required = exc.container
            finally:
                metrics.update(status="done" if runner.completed_preparation else "stopped")
                hashes = {rel: hashlib.sha256((study.extra.get(rel) or (study.kb_dir / rel)).read_bytes()).hexdigest()
                          for rel in study.files}
                from .model_profile import profile_state as model_profile_state
                effective_profile = model_profile_state(cfg, resolved_model=metrics.state.model)
                result = {"reason": reason, "quick_check": args.quick_check, "game_tools_registered": True, "success":runner.completed_preparation,
                          "engine":cfg.engine, "provider":cfg.provider, "runtime":cfg.runtime, "requested_model":cfg.model,
                          "environment": cfg.environment,
                          "knowledge_profile": cfg.knowledge_profile, "mode": cfg.mode, "sim_direct": cfg.sim,
                          "kb_study": study.summary(), "kb_hashes": hashes,
                          "kb_identity": study_identity(study.kb_dir),
                          "session_id": runner.session_id, "turns": runner.turns, "metrics": metrics.snapshot(),
                          "codex_player_login": cfg.codex_player_login, **profile_state, **effective_profile}
                if login_required:
                    result['login_required'] = login_required
                if cfg.engine == 'codex':
                    result.update(session_storage=environment.codex_storage, session_container=container)
                if run_log.is_crash(crash := sys.exception()):
                    result.update(reason=run_log.crash_reason(crash), error=run_log.describe(crash))
                (directory / "prepare_summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"[{cfg.engine}] {reason}；实际阅读 {study.progress():.1%}", flush=True)
    finally:
        live.close()
    if runner.completed_preparation and not args.quick_check:
        from .session_store import write_json
        from .control import RunControl
        write_json(directory/'run_state.json', {
            **({'session_storage': environment.codex_storage, 'session_container':container} if cfg.engine == 'codex' else {}),
            'engine':cfg.engine, 'provider':cfg.provider, 'runtime':cfg.runtime, 'mcp_port':cfg.mcp_port,
            'environment': cfg.environment,
            'agent':cfg.agent, 'save':'', 'save_slot':None, 'model':metrics.state.model,
            'requested_model':cfg.model, 'effort':metrics.state.effort, 'knowledge_profile':cfg.knowledge_profile, 'mode':cfg.mode,
            'session_id':runner.session_id, 'session_kind':'ready', 'prepared_dir':str(directory),
            'codex_player_login':cfg.codex_player_login,
            'sim':cfg.sim, 'sim_assist':False, 'cutscene_mode':cfg.cutscene_mode, 'max_minutes':240,
            **profile_state, **effective_profile})
        if adapter.fast and args.fast is not None:
            RunControl(directory).set_fast(args.fast == 'on')
    return 0 if runner.completed_preparation else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--engine", choices=list(RUNTIMES), default="codex")
    ap.add_argument("--environment", choices=tuple(ENVIRONMENTS))
    ap.add_argument("--provider", default=None)
    ap.add_argument("--agent", default=None)
    ap.add_argument("--profile", help="使用指定控制台预设的提示词和知识库")
    ap.add_argument("--codex-player-login", action="store_true", help="使用项目持久的 Codex player 登录")
    ap.add_argument("--knowledge", choices=["explore", "full"], default="explore")
    ap.add_argument('--sim', action=argparse.BooleanOptionalAction, default=None, help='速通准备时挂载只读 /sim')
    ap.add_argument("--model", default="", help="留空沿用 Codex 已登录配置，由服务回报实际模型")
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--max-minutes", type=float, default=60)
    ap.add_argument("--mcp-port", type=int, default=47780)
    ap.add_argument("--hud-port", type=int, default=47792)
    ap.add_argument("--output", help="由 HUD 后台分配的准备目录")
    ap.add_argument("--hud-managed", action="store_true", help="复用既有 HUD 服务")
    ap.add_argument("--fast", choices=["on", "off"], default=None)
    ap.add_argument("--quick-check", action="store_true", help="仅测试知识库索引的读取与遥测，不代表全库读完")
    args = ap.parse_args()
    args.agent = args.agent or args.engine + '-agent'
    from .game_process import hold_agent_label
    try:
        hold_agent_label(args.agent, args.knowledge == 'explore')
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
    return asyncio.run(prepare(args))


if __name__ == "__main__":
    run_log.install()
    raise SystemExit(main())
