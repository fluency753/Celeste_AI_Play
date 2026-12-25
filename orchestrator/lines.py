"""控制线：一台电脑上同时跑两次试玩时，每个游戏各占一条线，用桥接端口区分。

- 第一条线：默认端口（桥接 47774、OBS 时钟 47776、游戏工具 47780），游戏是控制台的“游戏位置”。只用一个游戏时就是它，
  行为与没有控制线时完全一样。
- 第二条线：另一组端口（桥接 47784、时钟 47786、游戏工具 47781），游戏是指定给它的 AI 专用副本
  （configs/local.console.json 的 second_line_dir）。指定时项目把副本常驻核心的端口改成这一组
  （副本 Saves 里的 modsettings-CelesteAIRuntime.celeste），撤销时改回默认。

每条线各有一把“只许一个主控”的锁、各自的最新运行指针（runs/lines/<桥接端口>.txt）和控制台启动记录；
两条线互不阻挡。智能体标签另有一把锁：容器和工作区按标签分开，两条线用同一个标签会互相顶掉容器，所以后来的那个会被拒绝。
runs/latest.txt 只记第一条线（网页 HUD、OBS 浏览器源、聊天会话照旧跟随它），
第二条线只记在自己的指针里，控制台用 ?line=<桥接端口> 查看和控制它。
第二条线不录像：OBS 只连一个时钟端口，录像只在第一条线上做。
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import time

from .config import REPO_ROOT

DEFAULT_BRIDGE_PORT = 47774
HUD_PORT = 47790        # 控制台与 HUD 服务，两条线共用
MUTEX_BASE = 'Local\\CelesteAIPlayController'
RUNTIME_SETTINGS = 'modsettings-CelesteAIRuntime.celeste'
SECOND_LINE_PREF = 'second_line_dir'


@dataclass(frozen=True)
class Line:
    number: int
    bridge_port: int
    clock_port: int
    mcp_port: int

    @property
    def label(self) -> str:
        return ('第一条线', '第二条线')[self.number - 1]

    def payload(self) -> dict:
        return {'number': self.number, 'label': self.label, 'bridge_port': self.bridge_port,
                'clock_port': self.clock_port, 'mcp_port': self.mcp_port}


LINES = (Line(1, 47774, 47776, 47780), Line(2, 47784, 47786, 47781))
FIRST, SECOND = LINES


def get(number) -> Line:
    """按编号取线（1 或 2）；其他值抛 ValueError。"""
    for line in LINES:
        if type(number) is int and number == line.number:
            return line
    raise ValueError('控制线只有第一条（1）和第二条（2）')


def by_bridge(bridge_port) -> Line | None:
    for line in LINES:
        if bridge_port == line.bridge_port:
            return line
    return None


def port_owner(port, bridge_port) -> str | None:
    """这个端口是不是已经有固定用途：是就说明是谁的。bridge_port 那条线自己的录制时钟端口不算；
    自定义桥接端口的游戏按第一条线算。"""
    own = by_bridge(bridge_port) or FIRST
    for line in LINES:
        if port == line.bridge_port:
            return f'{line.label}的桥接端口'
        if port == line.mcp_port:
            return f'{line.label}的游戏工具端口'
        if port == line.clock_port and line is not own:
            return f'{line.label}的录制时钟端口'
    return '控制台与 HUD 服务的端口' if port == HUD_PORT else None


def controller_mutex(bridge_port: int = DEFAULT_BRIDGE_PORT) -> str:
    """“只许一个主控”的锁按桥接端口区分。默认端口保持原来的名字，旧版工具与本版互相认得。"""
    if type(bridge_port) is not int or not 1024 <= bridge_port <= 65535:
        raise ValueError('桥接端口无效')
    return MUTEX_BASE if bridge_port == DEFAULT_BRIDGE_PORT else f'{MUTEX_BASE}-{bridge_port}'


def agent_mutex(agent: str, explore: bool) -> str:
    """“这个智能体标签正在用”的锁，名字就是容器名：标签和模式相同的试玩共用一个容器和工作区。
    Windows 的目录不分大小写，只差大小写的两个标签也是同一个工作区。"""
    from .container import container_name
    return 'Local\\' + container_name(agent + ('-explore' if explore else '')).lower()


def mutex_exists(name: str) -> bool:
    """这把命名互斥锁现在有没有人持有（只在 Windows 上有意义，其他系统返回 False）。"""
    if os.name != 'nt':
        return False
    import ctypes
    kernel = ctypes.windll.kernel32
    kernel.OpenMutexW.restype = ctypes.c_void_p
    handle = kernel.OpenMutexW(0x00100000, False, name)    # SYNCHRONIZE
    if handle:
        kernel.CloseHandle(ctypes.c_void_p(handle))
        return True
    return False


def other_running(bridge_port: int) -> list[Line]:
    """除 bridge_port 这条以外、主控锁正被持有的线。"""
    return [line for line in LINES if line.bridge_port != bridge_port and mutex_exists(controller_mutex(line.bridge_port))]


def argv_port(argv, flag: str, default: int) -> int:
    """从主控参数里取端口（--bridge-port 47784 或 --bridge-port=47784）；给了几次时与 argparse 一样以最后一次为准，
    没给时用默认值。"""
    argv = list(argv)
    found = default
    for index, value in enumerate(argv):
        if value == flag and index + 1 < len(argv):
            found = int(argv[index + 1])
        elif value.startswith(flag + '='):
            found = int(value.split('=', 1)[1])
    return found


def resume_directory(path, *, root=None):
    directory = Path(path)
    if not directory.is_absolute():
        base = root or Path.cwd()
        directory = base / directory if (base / directory).exists() else REPO_ROOT / directory
    return directory


def _resume_state(directory):
    """要续跑的运行记下的设置。拿锁之前就要读它，读不出来时说清是哪个目录、缺什么。"""
    from .session_store import load_json
    try:
        state = load_json(directory / 'run_state.json')
    except FileNotFoundError:
        raise ValueError(f'--resume：{directory} 里找不到 run_state.json（只能续跑带 run_state.json 的运行）') from None
    except (OSError, ValueError) as exc:
        raise ValueError(f'--resume：{directory} 的 run_state.json 读不出来：{exc}') from exc
    if not isinstance(state, dict):
        raise ValueError(f'--resume：{directory} 的 run_state.json 内容不对，不是一次运行的记录')
    return state


def controller_ports(argv, *, root=None, state=None):
    """锁与实际连接按同一组参数决定端口。后台宿主的相对运行路径以子进程的工作目录为准。"""
    if state is None:
        resume = None
        for i, arg in enumerate(argv):
            if arg == '--resume' and i + 1 < len(argv):
                resume = argv[i + 1]
            elif arg.startswith('--resume='):
                resume = arg.partition('=')[2]
        if resume:
            state = _resume_state(resume_directory(resume, root=root))
        else:
            state = {}
    return (argv_port(argv, '--bridge-port', state.get('bridge_port', DEFAULT_BRIDGE_PORT)),
            argv_port(argv, '--mcp-port', state.get('mcp_port', 47780)))


# ---------------------------------------------------------------- 每条线的最新运行

def pointer(bridge_port: int, root: Path | None = None) -> Path:
    return (root or REPO_ROOT) / 'runs' / 'lines' / f'{int(bridge_port)}.txt'


def identify_run(run_dir, bridge_port):
    """Mark pointer-managed runs before run_state exists, including failed startups."""
    from .session_store import write_json
    write_json(Path(run_dir) / 'control_line.json', {'bridge_port': bridge_port})


def publish_latest(run_dir, bridge_port: int = DEFAULT_BRIDGE_PORT, *, root: Path | None = None) -> dict:
    """发布本线指针和适用的共享指针。返回各自的旧值，供录制交接失败时撤销。"""
    from .session_store import locked_write
    root = root or REPO_ROOT
    runs = root / 'runs'
    if not (Path(run_dir) / 'control_line.json').exists():
        identify_run(run_dir, bridge_port)
    line = pointer(bridge_port, root)
    paths = [line] if bridge_port == SECOND.bridge_port else [line, runs / 'latest.txt']
    previous = {}
    with locked_write(runs / 'lines' / 'publish.lock'):
        try:
            for path in paths:
                old = path.read_text(encoding='utf-8') if path.exists() else None
                _write_text(path, str(run_dir))
                previous[path] = old
        except OSError:
            _restore_pointers(run_dir, previous)
            raise
        finally:
            _scan_cache.clear()
    return previous


def _restore_pointers(run_dir, previous):
    for path, value in previous.items():
        if path.exists() and path.read_text(encoding='utf-8').strip() == str(run_dir):
            if value is None:
                path.unlink()
            else:
                _write_text(path, value)


def restore_latest(run_dir, previous_dir, bridge_port: int = DEFAULT_BRIDGE_PORT, *, root: Path | None = None,
                   publication=None) -> None:
    """只撤回本次发布仍持有的指针，不影响其他线的更新。"""
    from .session_store import locked_write
    runs = (root or REPO_ROOT) / 'runs'
    if publication is None:
        publication = {path: str(previous_dir) for path in (runs / 'latest.txt', pointer(bridge_port, root))}
    with locked_write(runs / 'lines' / 'publish.lock'):
        _restore_pointers(run_dir, publication)
        _scan_cache.clear()


def _read_dir(path: Path) -> Path | None:
    try:
        value = path.read_text(encoding='utf-8-sig').strip()
    except OSError:
        return None
    return Path(value) if value and Path(value).is_dir() else None


def run_bridge_port(run_dir) -> int:
    """一次运行用的桥接端口（run_state.json 没写时是默认端口）。"""
    try:
        path = Path(run_dir) / 'run_state.json'
        if not path.exists():
            path = Path(run_dir) / 'control_line.json'
        state = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return DEFAULT_BRIDGE_PORT
    port = state.get('bridge_port', DEFAULT_BRIDGE_PORT) if isinstance(state, dict) else DEFAULT_BRIDGE_PORT
    return port if type(port) is int else DEFAULT_BRIDGE_PORT


SCAN_LIMIT = 40     # 找本版以前的运行时最多看最近这么多个运行目录（控制台的运行列表也只列这么多）
SCAN_CACHE_S = 30   # 控制台每几秒查一次状态：翻找结果在这段时间里沿用
_scan_cache: dict = {}


def latest_run(bridge_port: int | None = None, *, root: Path | None = None) -> Path | None:
    """bridge_port 为 None 时是全局最新运行（runs/latest.txt）；给了端口时是那条线的最新运行：
    全局最新运行就在这条线上时取它（只用一条线时与原来完全一样），否则取这条线的指针；
    本版以前留下的运行没有指针，再按 run_state.json 里的桥接端口在最近的运行里找。"""
    root = root or REPO_ROOT
    latest = _read_dir(root / 'runs' / 'latest.txt')
    if bridge_port is None:
        return latest
    if latest is not None and run_bridge_port(latest) == bridge_port:
        return latest
    path = pointer(bridge_port, root)
    own = _read_dir(path)
    if own is not None:
        return own
    key = (str(root), bridge_port)
    cached = _scan_cache.get(key)
    if cached and time.monotonic() - cached[0] < SCAN_CACHE_S:
        return cached[1]
    result = _scan_legacy(root, bridge_port)
    _scan_cache[key] = (time.monotonic(), result)
    return result


def _scan_legacy(root, bridge_port):
    found = sorted((p.parent for p in (root / 'runs').glob('*/*/run_state.json')
                    if p.parent.name[:8].isdigit()), key=lambda d: d.name, reverse=True)
    return next((d for d in found[:SCAN_LIMIT] if not (d / 'control_line.json').exists()
                 and run_bridge_port(d) == bridge_port), None)


# ---------------------------------------------------------------- 游戏目录与常驻核心端口

def _saves_dir(game_dir: Path) -> Path:
    from .game_instance import _instance_saves, info
    game_dir = Path(game_dir)
    if info(game_dir):
        return _instance_saves(game_dir.resolve())
    return game_dir / 'Saves'


def runtime_ports(game_dir) -> tuple[int, int]:
    """这个游戏的常驻核心监听的端口（桥接、时钟）；没有设置文件或没写时是默认值。"""
    path = _saves_dir(Path(game_dir)) / RUNTIME_SETTINGS
    port, clock = FIRST.bridge_port, FIRST.clock_port
    try:
        text = path.read_text(encoding='utf-8-sig')
    except OSError:
        return port, clock
    for raw in text.splitlines():
        match = re.fullmatch(r'\s*(Port|ClockPort)\s*:\s*(\d+)\s*', raw)
        if match:
            value = int(match.group(2))
            if match.group(1) == 'Port':
                port = value
            else:
                clock = value
    return port, clock


def line_of_game(game_dir) -> Line | None:
    return by_bridge(runtime_ports(game_dir)[0])


def _rewrite_runtime_ports(text: str, port: int, clock: int) -> str:
    eol = '\r\n' if '\r\n' in text else '\n'
    lines, seen = [], set()
    for raw in text.splitlines():
        match = re.fullmatch(r'(\s*)(Port|ClockPort)(\s*:\s*)\d+\s*', raw)
        if match:
            key = match.group(2)
            if key in seen:
                continue
            seen.add(key)
            raw = f'{match.group(1)}{key}{match.group(3)}{port if key == "Port" else clock}'
        lines.append(raw)
    for key, value in (('Port', port), ('ClockPort', clock)):
        if key not in seen:
            lines.append(f'{key}: {value}')
    return eol.join(lines) + eol


def _write_text(path: Path, text: str) -> None:
    import tempfile
    from .session_store import replace_file
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='', dir=path.parent,
                                         prefix=path.name + '.', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
        replace_file(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _prefs_path() -> Path:
    return REPO_ROOT / 'configs' / 'local.console.json'


def _read_prefs() -> dict:
    try:
        data = json.loads(_prefs_path().read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_prefs(data: dict) -> None:
    from .session_store import write_json
    path = _prefs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, data, indent=2)


def second_line_dir() -> Path | None:
    """指定给第二条线的 AI 副本目录；没指定、目录不在或已不是副本时返回 None。"""
    from .game_instance import info
    value = _read_prefs().get(SECOND_LINE_PREF)
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(value)
    return path if path.is_dir() and info(path) else None


def first_line_dir() -> Path | None:
    """第一条线的游戏：照旧按命令行、CELESTE_DIR、控制台游戏位置等找。找不到时返回 None。"""
    from .gamepaths import celeste_candidates
    found = celeste_candidates()
    return found[0] if found else None


def game_dir(line: Line) -> Path | None:
    return first_line_dir() if line.number == 1 else second_line_dir()


def configured() -> list[Line]:
    """已启用的线：第一条总在；第二条只在指定了副本时出现。"""
    return [FIRST, SECOND] if second_line_dir() is not None else [FIRST]


def _same(a, b) -> bool:
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except OSError:
        return False


def assign(game_dir, number: int, *, log=print) -> dict:
    """把 AI 副本放到第 number 条线：改它常驻核心的端口（先备份原设置），并记下第二条线的副本。
    游戏必须没在运行（常驻核心只在启动时读端口）。个人安装只能在第一条线。"""
    from .game_instance import game_processes, info
    line = get(number)
    marker = info(game_dir) if game_dir else None
    if marker is None:
        raise ValueError('只有 AI 专用副本能换控制线；个人安装固定在第一条线')
    target = Path(marker['dir']).resolve()
    if line.number == 2 and (first := first_line_dir()) is not None and _same(first, target):
        raise ValueError('这个副本正是控制台现在的游戏位置（第一条线的游戏）；先把游戏位置改回个人安装，再把副本放到第二条线')
    if game_processes(target):
        raise ValueError('这个副本的游戏正在运行；退出游戏后再换线（常驻核心只在启动时读端口）')
    path = _saves_dir(target) / RUNTIME_SETTINGS
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = None
    original = raw.decode('utf-8-sig') if raw is not None else None    # 按字节读：保留原来的换行
    changed = _rewrite_runtime_ports(original or '', line.bridge_port, line.clock_port)
    backup = None
    if raw is not None and changed != original:
        backup = path.with_name(f'{RUNTIME_SETTINGS}.{time.strftime("%Y%m%d-%H%M%S")}.bak')
        backup.write_bytes(raw)
    if changed != original:
        _write_text(path, changed)
    prefs = _read_prefs()
    current = prefs.get(SECOND_LINE_PREF)
    if line.number == 2:
        prefs[SECOND_LINE_PREF] = str(target)
    elif isinstance(current, str) and current and _same(current, target):
        prefs.pop(SECOND_LINE_PREF, None)
    if prefs != _read_prefs():
        _write_prefs(prefs)
    log(f'[lines] {target} 已放到{line.label}：常驻核心端口 {line.bridge_port}、时钟 {line.clock_port}'
        + (f'（原设置备份 {backup.name}）' if backup else ''))
    return {'dir': str(target), **line.payload(), 'backup': str(backup) if backup else None}


def check_game(line: Line, game_dir) -> None:
    """开跑前核对：这条线的游戏常驻核心确实监听这条线的端口。"""
    port, _clock = runtime_ports(game_dir)
    if port != line.bridge_port:
        raise ValueError(f'{game_dir} 的常驻核心端口是 {port}，不是{line.label}的 {line.bridge_port}；'
                         '用 python tools/game_instance.py line 换线后重启这个游戏')


def launch_argv(line: Line) -> list[str]:
    """控制台在某条线上开新运行时附加的参数。第一条线不加任何参数（与没有控制线时一样）。"""
    if line.number == 1:
        return []
    directory = second_line_dir()
    if directory is None:
        raise ValueError('还没有指定第二条线的 AI 副本')
    check_game(line, directory)
    return ['--bridge-port', str(line.bridge_port), '--mcp-port', str(line.mcp_port),
            '--celeste-dir', str(directory), '--no-record']
