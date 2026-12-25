"""Windows 独立试玩宿主；由 WMI 服务启动，不依赖 Codex 的命令进程树。"""
import argparse
import ctypes
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parent.parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def console_python() -> str:
    """独立宿主与它启动的服务都用控制台版的 python.exe（窗口隐藏）。从 pythonw.exe 里启动时（例如控制台的启动器
    CelesteAIConsole.exe）也换成同一目录下的 python.exe：pythonw 没有控制台，它启动的 tasklist、docker、powershell 等
    命令行程序每次都会各自弹出一个黑色窗口；python.exe 的隐藏控制台则由这些子进程继承，不会弹窗。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and (exe.parent / "python.exe").is_file():
        return str(exe.parent / "python.exe")
    return sys.executable


# 两个上限只用来判断“卡住了”；正常启动一两秒就返回，上限放宽不会让它变慢。刚开机、杀毒软件在扫描或机器很忙时，
# PowerShell 冷启动加上 WMI 调用可以用掉几十秒（2026-11-13 持续集成的 Windows 运行器上超过了原来的 30 秒）。
# 到期时宿主进程可能已经建好（所以不算 LaunchRejected，调用方不会换目录重试），宁可多等，不要早早报错。
POWERSHELL_WAIT_S = 120     # 等 PowerShell 通过 WMI 建出宿主进程
HOST_READY_WAIT_S = 60      # 再等宿主写出状态文件


class LaunchRejected(RuntimeError):
    """Windows 明确没有创建宿主进程（WMI 返回失败或 PowerShell 调用失败），可以安全地换目录重试。"""


# WMI 拒绝访问（WBEM_E_ACCESS_DENIED）。2026-11-20 实际遇到的原因：程序目录被打上了“低完整性”标签，
# 从目录里启动的 Python 因此是低完整性进程，没有权限经 WMI 建进程。
WMI_ACCESS_DENIED = "0x80041003"
ACCESS_DENIED_HINT = ("（Windows 拒绝经 WMI 建进程。常见原因是程序目录被设成了低完整性级别："
                      "用 icacls 查看程序目录，出现 Low Mandatory Level 时运行 tools\\clear_integrity_label.ps1 "
                      "去掉标签；也可能是安全软件拦截）")


def _oem_encoding():
    try:
        return f"cp{ctypes.windll.kernel32.GetOEMCP()}"
    except (AttributeError, OSError):
        return "utf-8"


def _console_text(data):
    """Windows PowerShell 5.1 按控制台代码页（中文系统是 GBK）写出重定向的输出。按 UTF-8 解不开时改按 OEM
    代码页解，解不出的字替换掉，不让报错原文丢失。"""
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode(_oem_encoding(), errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def launch(arguments, *, probe=False, service="play", directory=None):
    if os.name != "nt":
        raise RuntimeError("独立宿主目前只支持 Windows")
    if service not in {"play", "chat", "prepare", "hud", "hud-window"}:
        raise ValueError("未知后台服务")
    base = (ROOT / "local" / "background").resolve()
    directory = Path(directory).resolve() if directory is not None else base / (time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
    if directory.parent != base:
        raise ValueError("后台宿主目录必须直接位于 local/background")
    directory.mkdir(parents=True, exist_ok=False)
    manifest = directory / "launch.json"
    manifest.write_text(json.dumps({"arguments": arguments, "probe": probe, "service": service,
        "codex_cli": os.environ.get("CODEX_APP_RUNTIME_CLI_PATH")}, ensure_ascii=False), encoding="utf-8")
    command = subprocess.list2cmdline([console_python(), "-X", "utf8", "-m", "orchestrator.background",
                                       "--worker", str(manifest)])
    quote = lambda value: "'" + str(value).replace("'", "''") + "'"
    script = ("$ErrorActionPreference='Stop'; "
              "$startup=New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ShowWindow=[uint16]0}; "
              "$result=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{"
              f"CommandLine={quote(command)};CurrentDirectory={quote(ROOT)};ProcessStartupInformation=$startup" + "}; "
              "$result | Select-Object ReturnValue,ProcessId | ConvertTo-Json -Compress")
    try:
        # 按字节读：PowerShell 的报错是控制台代码页的文字，按 UTF-8 解码会在读取线程里失败，报错原文就丢了。
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                                timeout=POWERSHELL_WAIT_S, check=True)
    except subprocess.CalledProcessError as exc:
        # ErrorActionPreference=Stop: Invoke-CimMethod failed, so no process exists.
        detail = (_console_text(exc.stderr).strip() or _console_text(exc.stdout).strip() or str(exc))
        if WMI_ACCESS_DENIED in detail:
            detail += ACCESS_DENIED_HINT
        raise LaunchRejected(f"Windows 独立启动失败：{detail}") from exc
    created = json.loads(_console_text(result.stdout).strip())
    if created["ReturnValue"]:
        raise LaunchRejected(f"Windows 独立启动失败：{created}")
    from .session_store import load_json
    deadline = time.monotonic() + HOST_READY_WAIT_S
    while time.monotonic() < deadline:
        status = directory / "status.json"
        if status.exists():
            try:
                # Shared read; the host may be replacing the file at this instant (Windows sharing violation).
                data = load_json(status)
            except (OSError, ValueError):
                time.sleep(.1)
                continue
            if data.get("error"):
                raise RuntimeError(data["error"])
            return directory, data
        time.sleep(.1)
    raise RuntimeError(f"宿主未确认就绪，请检查 {directory}")


def worker(manifest):
    directory = manifest.parent
    data = json.loads(manifest.read_text(encoding="utf-8"))
    status = {"host_pid": os.getpid(), "started_wall": time.time(), "state": "starting"}
    def save():
        from .session_store import write_json
        write_json(directory / "status.json", status)   # Atomic, retries short Windows sharing conflicts.
    mutex = None
    try:
        if not data.get("probe") and data.get("service") not in {"hud", "hud-window"}:
            from .lines import by_bridge, controller_mutex, controller_ports
            bridge_port, port = controller_ports(data["arguments"], root=ROOT)
            if data.get('service', 'play') == 'play':
                # Pin the same endpoints in the child even if the source directory changes.
                data["arguments"] = [*data["arguments"], '--bridge-port', str(bridge_port), '--mcp-port', str(port)]
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateMutexW.restype = ctypes.c_void_p
            ctypes.set_last_error(0)
            # 锁按桥接端口区分：两条控制线（两个游戏）可以各有一个主控，同一条线只许一个
            mutex = kernel.CreateMutexW(None, False, controller_mutex(bridge_port))
            if not mutex or ctypes.get_last_error() == 183:
                line = by_bridge(bridge_port)
                raise RuntimeError(f"{line.label if line else f'桥接端口 {bridge_port} '}的试玩主控已经运行，拒绝重复启动"
                                   if bridge_port != 47774 else "独立试玩主控已经运行，拒绝重复启动")
            with socket.socket() as check:
                check.settimeout(1)
                if check.connect_ex(("127.0.0.1", port)) == 0:
                    raise RuntimeError(f"游戏主控端口 {port} 已被占用，拒绝接管现有连接")
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["CELESTE_CONTROLLER_HOST"] = str(directory.resolve())
        docker = Path("D:/Program Files/Docker/Docker/resources/bin")
        if docker.is_dir():
            env["PATH"] = str(docker) + os.pathsep + env.get("PATH", "")
        if data.get("codex_cli"):
            env["CODEX_APP_RUNTIME_CLI_PATH"] = data["codex_cli"]
        for name in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_APP_TOOLS_PIPE_PATH", "CODEX_TOOL_CALL_ID"):
            env.pop(name, None)
        if data.get("probe"):
            command = [console_python(), "-c", "import time; time.sleep(12)"]
        else:
            module = {"play": "orchestrator.run", "chat": "orchestrator.chat", "prepare": "orchestrator.preparation", "hud": "overlay.server",
                      "hud-window": "overlay.window"}[data.get("service", "play")]
            command = [console_python(), "-X", "utf8", "-m", module, *data["arguments"]]
        with (directory / "output.log").open("ab", buffering=0) as output:
            process = subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                       stdout=output, stderr=subprocess.STDOUT,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
            status.update(child_pid=process.pid, state="running")
            save()
            status.update(exit_code=process.wait(), state="exited", ended_wall=time.time())
    except Exception as exc:
        status.update(state="failed", error=str(exc), ended_wall=time.time())
    finally:
        save()
        if mutex:
            kernel.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel.CloseHandle(mutex)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--probe", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.worker:
        worker(args.worker)
        return
    arguments = args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments
    if not arguments and not args.probe:
        parser.error("请在 -- 后提供主控参数")
    directory, status = launch(arguments, probe=args.probe)
    print(json.dumps({"directory": str(directory), **status}, ensure_ascii=False))


if __name__ == "__main__":
    main()
