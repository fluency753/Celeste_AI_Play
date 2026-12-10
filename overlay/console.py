"""打开控制台窗口（Windows 用 pywebview，其他系统或没装 pywebview 时用浏览器）。

    python -m overlay.console              # 打开当前 HUD 服务的控制台
    python -m overlay.console --browser    # 用默认浏览器打开
    CelesteAIConsole.exe                   # 仓库根目录的启动器（Windows），等同第一行；控制台已经开着时把窗口提到前面

控制台的数据来自 HUD 服务。没有 HUD 服务在运行时，这里把它作为独立的后台进程启动（Windows 用
orchestrator/background.py 的独立宿主），关掉控制台窗口不会让正在进行的运行失去 HUD；窗口开着时每几秒检查一次，
服务断了（例如它原本跟着某次运行的主控一起退出）就重新启动。
"""
from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from .hud_startup import DEFAULT_PORTS, HUD_PORT_IN_USE_EXIT, hud_targets, loopback_status, matches_run, probe_json, probe_state

REPO_ROOT = Path(__file__).resolve().parent.parent
TITLE = "Celeste AI 控制台"


class HudPortInUse(SystemExit):
    """The port is occupied or claimed by another HUD service."""


def _serving(port: int) -> bool:
    return probe_state(port) is not None and loopback_status(port, "/console") == 200


def stop_service(port: int) -> None:
    """结束监听这个端口的旧 HUD 服务（只在 Windows；有主控在运行时不做）。"""
    from overlay.console_api import orchestrator_status
    if orchestrator_status()["running"]:
        raise SystemExit("有主控在运行，不能重启 HUD 服务；等运行结束再试")
    script = (f"Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue | "
              "ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }")
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30)
    time.sleep(1)


def ensure_service(port: int, restart: bool = False, *, expected_run: Path | None = None) -> None:
    """HUD 服务（含控制台接口）在不在；不在就作为独立进程启动，最多等 10 秒。端口上是没有控制台的旧版服务时，
    --restart-service 才结束它，否则提示。"""
    from orchestrator.background import console_python
    from orchestrator.session_store import load_json

    if _serving(port):
        return
    state = probe_state(port)
    if state is not None:
        if expected_run is not None and (not matches_run(state, expected_run)
                                        or _session_management(port, state, expected_run) is not True):
            raise HudPortInUse(f'端口 {port} 已由其他运行使用，或服务无法确认是否支持控制台。')
        if not restart or sys.platform != "win32":
            raise SystemExit(f"端口 {port} 上是旧版 HUD 服务（没有控制台）：用 python -m overlay.console --restart-service "
                             "结束它并启动新版，或手动结束那个 python -m overlay.server 进程")
        stop_service(port)
    python = console_python()
    if sys.platform == "win32":
        executable = "& '" + python.replace("'", "''") + "'"
    else:
        executable = shlex.quote(python)
    diagnostic = f"可在仓库目录运行\n{executable} -X utf8 -m overlay.server --port {port}"
    process = None
    status_path = None
    log_start = 0
    if sys.platform == "win32":
        from orchestrator.background import launch
        try:
            directory, _ = launch(["--port", str(port)], service="hud")
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            if _serving(port):
                return
            raise SystemExit(f"HUD 服务无法启动（端口 {port}）：{exc}\n{diagnostic}") from exc
        status_path = directory / "status.json"
        log = directory / "output.log"
    else:
        log = REPO_ROOT / "build" / "hud-service.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as stream:
            log_start = stream.tell()
            process = subprocess.Popen([python, "-X", "utf8", "-m", "overlay.server", "--port", str(port)],
                                       cwd=REPO_ROOT, stdout=stream, stderr=stream, stdin=subprocess.DEVNULL,
                                       start_new_session=True)
    deadline = time.monotonic() + 10
    status = {}
    while time.monotonic() < deadline:
        if _serving(port):
            return
        if status_path is not None:
            try:
                status = load_json(status_path)
            except (OSError, ValueError):
                status = {}
            if status.get("state") in ("failed", "exited"):
                break
        elif process.poll() is not None:
            break
        time.sleep(0.2)
    if _serving(port):
        return
    try:
        with log.open("rb") as stream:
            stream.seek(max(log_start, log.stat().st_size - 4096))
            tail = stream.read().decode("utf-8", errors="replace").strip().splitlines()
    except OSError:
        tail = []
    detail = status.get("error") or (tail[-1] if tail else "未收到服务就绪响应")
    exit_code = process.poll() if process is not None else status.get("exit_code")
    failure = HudPortInUse if exit_code == HUD_PORT_IN_USE_EXIT else SystemExit
    raise failure(f"HUD 服务无法启动（端口 {port}）：{detail}\n日志 {log}\n{diagnostic}")


def _session_management(port, state, run):
    if 'session_management' not in state:
        # Older HUD services expose this capability only on the normal control endpoint.
        state = probe_json(port, '/api/control', max_bytes=None)
        if state is None:
            return None
        if not matches_run(state, run):
            return False
    return state.get('session_management')


def default_console_port():
    run, ports = hud_targets(REPO_ROOT)
    candidates = []
    for port in ports:
        state = probe_state(port)
        can_start = state is None
        if matches_run(state, run) and _session_management(port, state, run) is True:
            if loopback_status(port, '/console') == 200:
                return port
            can_start = True
        candidates.append((port, can_start))

    failures = []
    for port, can_start in candidates:
        if not can_start:
            failures.append(f'端口 {port} 显示其他运行或固定预览。')
            continue
        try:
            ensure_service(port, expected_run=run)
        except HudPortInUse as exc:
            failures.append(str(exc))
            continue
        state = probe_state(port)
        if matches_run(state, run) and _session_management(port, state, run) is True:
            return port
        failures.append(f'端口 {port} 的服务未确认正在显示当前运行。')
    raise SystemExit('\n'.join(failures))


def _watch(port: int, stop: threading.Event) -> None:
    while not stop.wait(5):
        try:
            ensure_service(port)
        except SystemExit:
            pass        # 旧版服务占着端口：不在后台擅自结束它


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, help="显式指定 HUD 服务端口（省略时查找当前运行）")
    ap.add_argument("--browser", action="store_true", help="用默认浏览器打开，不开独立窗口")
    ap.add_argument("--restart-service", action="store_true", help="端口上是旧版 HUD 服务时结束它、启动新版（没有主控在运行时）")
    ap.add_argument("--respawn-service", action="store_true",
                    help="（控制台一键更新后自动调用）等端口上的 HUD 服务退出，再启动新的，不开窗口")
    args = ap.parse_args()
    if args.respawn_service:
        port = DEFAULT_PORTS[0] if args.port is None else args.port
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and loopback_status(port, "/console") is not None:
            time.sleep(0.3)
        ensure_service(port)
        return 0
    port = args.port
    if port is None and not args.restart_service:
        port = default_console_port()
    else:
        port = DEFAULT_PORTS[0] if port is None else port
        ensure_service(port, restart=args.restart_service)
    url = f"http://127.0.0.1:{port}/console"
    try:
        import webview  # pywebview（requirements.txt），用系统自带的 WebView2
    except ImportError:
        webview = None
    if args.browser or webview is None:
        webbrowser.open(url)
        print(f"控制台：{url}", flush=True)
        return 0
    stop = threading.Event()
    threading.Thread(target=_watch, args=(port, stop), daemon=True).start()
    window = webview.create_window(TITLE, url, width=1440, height=920, min_size=(760, 600), background_color="#141729")
    from .webview_host import disable_unused_response_observer
    disable_unused_response_observer(window)
    webview.start()
    stop.set()
    return 0


def _show_error(text: str) -> None:
    """没有控制台窗口时（用 pythonw 或启动器 CelesteAIConsole.exe 打开）用对话框显示错误。"""
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, TITLE, 0x10)
    else:
        print(text, file=sys.stderr)


def run() -> int:
    if sys.stderr is not None and sys.stdout is not None:
        return main()
    try:                          # pythonw：没有标准输出，出错时弹对话框
        return main()
    except SystemExit as exc:
        if exc.code not in (None, 0):
            _show_error(str(exc.code))
        return 0 if exc.code in (None, 0) else 1
    except Exception as exc:  # noqa: BLE001
        _show_error(f"控制台没能打开：{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(run())
