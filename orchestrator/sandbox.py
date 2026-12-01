"""在智能体容器里、零网络的沙箱中运行智能体自写的程序（自动重试时的重算程序）。

与 Claude Code 的 Bash 沙箱同一种隔离（bubblewrap）：
- 独立的网络命名空间，没有任何网卡（连 Anthropic 和主控端口也连不上）；
- 整个文件系统只读，只有 /workspace 与 /tmp 可写；
- 清空环境变量（看不到登录令牌），只设 PATH、HOME、LANG 和主控传入的 CELESTE_* 变量；
- 外面再套一层 timeout，超时连同子进程一起结束。
"""
from __future__ import annotations

import subprocess
import os
import shutil
import signal
import time
from dataclasses import dataclass

from .config import find_docker_exe

from .program_sandbox import PATH, SHELL, TIMEOUT, bwrap_args


@dataclass
class ProgramResult:
    returncode: int
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


def _text(value) -> str:
    return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else value or ''


def run_program(container: str, command: str, timeout_s: float, env: dict[str, str] | None = None) -> ProgramResult:
    timeout_s = max(1.0, float(timeout_s))
    argv = [find_docker_exe(), "exec", "-u", "agent", "-w", "/workspace", container,
            TIMEOUT, "-k", "2", f"{timeout_s:g}", *bwrap_args(env), "--", SHELL, "-c", command]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(argv, input="", capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout_s + 15)
        returncode, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        returncode = 124
        stdout, stderr = _text(exc.stdout), _text(exc.stderr)
    seconds = time.monotonic() - t0
    result = ProgramResult(returncode, _text(stdout), _text(stderr), seconds, timed_out=returncode in (124, 137))
    return result


def run_host_program(workspace, command, timeout_s, *, env):
    """Run a requested retry in the host environment, limiting its run time."""
    windows = os.name == 'nt'
    if windows:
        shell = shutil.which('pwsh') or shutil.which('powershell')
        if not shell:
            raise RuntimeError('本机未找到 PowerShell，无法执行重算程序')
        argv = [shell, '-NoProfile', '-NonInteractive', '-Command', command]
    else:
        argv = [os.environ.get('SHELL') or '/bin/sh', '-c', command]
    t0 = time.monotonic()
    timed_out = False
    shell_paths = {'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP', 'USERPROFILE',
                   'HOME', 'LANG', 'LC_ALL', 'SHELL', 'PROCESSOR_ARCHITECTURE'}
    program_env = {key: value for key, value in os.environ.items() if key.upper() in shell_paths}
    program_env.update({key: str(value) for key, value in env.items()})
    with subprocess.Popen(argv, cwd=workspace, env=program_env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=not windows,
                          creationflags=subprocess.CREATE_NO_WINDOW if windows else 0) as process:
        try:
            stdout, stderr = process.communicate(timeout=max(1.0, float(timeout_s)))
        except subprocess.TimeoutExpired:
            timed_out = True
            if windows:
                try:
                    subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True,
                                   check=False, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
                except (OSError, subprocess.TimeoutExpired):
                    pass  # The direct child is still stopped below.
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.poll() is None:
                process.kill()
            try:
                stdout, stderr = process.communicate(timeout=5)
            except subprocess.TimeoutExpired as exc:
                stdout, stderr = exc.stdout, exc.stderr
    return ProgramResult(124 if timed_out else process.returncode, _text(stdout), _text(stderr),
                         time.monotonic() - t0, timed_out)
