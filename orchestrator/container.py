"""智能体容器的生命周期：每个智能体标签一个常驻容器，按需创建、启动与校验。

容器里：/workspace 挂载宿主机的 workspaces/<标签>/（可写），/kb 挂载仓库的 kb/（只读），
/home/agent/.claude 是独立的数据卷（会话记录，便于中断后续跑）。游戏目录、存档、OBS 都不挂载。
Codex 使用独立的 /home/agent/.codex 持久卷，普通启动不导入宿主登录或会话。
不限额直接调用预置模拟器时（见 sim_mode.py），本机的 sim/dist 只读挂到 /sim（有官方地图数据 sim/maps 时另挂到 /maps，
供容器里的模拟器跨房间与重生）；限额时模拟器仅由
主控的私有 worker 使用，不挂入 agent 容器。工作区的 /workspace/.git 固定为真实目录并单独嵌套挂载（两个执行器相同），
智能体可以直接在工作区根目录用 git 管理自己的程序与笔记。
配置变了要重建容器时，旧容器 /tmp 里的东西（智能体常把程序和中间结果放在 Claude Code 的 /tmp/claude-<uid>）
先打包到本机 local/container_tmp/，新容器建好后恢复属主与权限；Codex 的进程目录由新进程重建。
本机设置 configs/local.container.json 的 gpu_agents 列出的智能体（Claude 执行器）用 --gpus all 建容器、关掉 Bash 沙箱，
程序能用宿主的 NVIDIA 显卡（镜像里有 CUDA 编译器），见 gpu_enabled。
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tarfile
import time
from pathlib import Path, PurePosixPath

from . import config as _config
from .config import REPO_ROOT, RunConfig, find_docker_exe

LABEL = "celeste-ai-play"
PLAYER_LOGIN_MOUNT = '/var/lib/celeste-codex-login'
PLAYER_LOGIN_VOLUME = 'celeste-player-codex-auth-v1'
CODEX_CONTEXT_CONFIG_LABEL = f'{LABEL}.codex_initial_context'
CODEX_TMP_RUNTIME = ('tmp/codex-daemon-1500', 'tmp/codex-bwrap-synthetic-mount-targets-1500')


def slug(agent: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]", "-", agent)


def container_name(agent: str) -> str:
    return f"celeste-agent-{slug(agent)}"


def _run_container_name(cfg: RunConfig) -> str:
    tag = cfg.agent + ('-explore' if cfg.knowledge_profile == 'explore' else '')
    normal = container_name(tag)
    if cfg.engine != 'claude' or not cfg.native_continuation:
        return normal
    running = docker('ps', '--filter', 'name=^/' + re.escape(normal) + '$', '--format', '{{.Names}}')
    if normal in running.stdout.splitlines():
        processes = docker('top', normal, '-eo', 'pid,uid,comm').stdout.splitlines()
        if not processes or not any('UID' == heading for heading in processes[0].split()):
            raise RuntimeError(f'无法核对 {normal} 是否仍在使用原试玩会话。')
        if any(row.split()[1] == '1500' for row in processes[1:] if len(row.split()) >= 2):
            raise RuntimeError(f'{normal} 仍有试玩进程。请停下原会话后续跑，或为试验使用独立的智能体标签。')
    return f'celeste-native-goal-trial-{slug(tag)}'


def docker(*args: str, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess:
    result = subprocess.run([find_docker_exe(), *args], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:3])} 失败：{(result.stderr or result.stdout).strip()}")
    return result


def _sim_label(cfg: RunConfig) -> str:
    from .sim_mode import agent_sim, controller_owned
    from .sim_relay import enabled
    if enabled(cfg):
        return 'relay-v1'
    return "1" if agent_sim(cfg) else ("host-only-v1" if controller_owned(cfg) else "0")


def _labels(cfg: RunConfig) -> dict[str, str]:
    return {f"{LABEL}.image": cfg.image, f"{LABEL}.mcp_port": str(cfg.mcp_port),
            f"{LABEL}.seccomp": "unconfined" if cfg.seccomp_unconfined else "default", f"{LABEL}.init": "1",
            f"{LABEL}.sim": _sim_label(cfg), f"{LABEL}.provider": cfg.provider,
            f"{LABEL}.knowledge": cfg.knowledge_profile,
            f"{LABEL}.workspace_tag": cfg.workspace_dir.name,
            f"{LABEL}.domains": ",".join(cfg.provider_domains),
            f"{LABEL}.host_ports": ",".join(str(p) for p in cfg.provider_host_ports),
            # /kb 挂的是知识库本身（0）还是同步出来的副本（1：有不给看的文件或本机追加资料，见 kb_access.py）；
            # 之前建的容器没有这个标签，按 0 算
            f"{LABEL}.kb_view": "1" if cfg.kb_view else "0",
            **({f'{LABEL}.kb_layout': str(cfg.kb_dir)} if cfg.kb_view else {}),
            f"{LABEL}.git_mount": 'workspace-dir-v1',
            # 用不用显卡（之前建的容器没有这个标签，按 0 算；开关一变就按重建流程重建，/tmp 照常保留）
            f"{LABEL}.gpus": "all" if gpu_enabled(cfg) else "0",
            **({f"{LABEL}.codex_home": '1'} if cfg.engine == 'codex' else {}),
            **({f"{LABEL}.codex_player_login": '1'} if cfg.engine == 'codex' and cfg.codex_player_login else {})}


LABEL_DEFAULTS = {f"{LABEL}.kb_view": "0", f"{LABEL}.gpus": "0"}


def gpu_settings_path() -> Path:
    """本机容器设置（不入库）：{"gpu_agents": ["智能体标签", ...]}，见 docs/DEPLOY.md「容器显卡」。"""
    return _config.REPO_ROOT / "configs" / "local.container.json"


def gpu_enabled(cfg: RunConfig) -> bool:
    """这个智能体的容器要不要用宿主的 NVIDIA 显卡：本机设置的 gpu_agents 列了它的标签，且是 Claude 执行器。
    开了就用 --gpus all 建容器，并让入口脚本关掉 Claude Code 的 Bash 沙箱（沙箱的 bwrap --dev /dev 会藏起显卡设备，
    没有放行选项）；容器与出站防火墙照旧。没有这个文件时不开；文件写错时报错，不悄悄当成没开。"""
    if cfg.engine == 'codex':
        return False
    path = gpu_settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"本机容器设置 {path} 读不出来：{exc}") from exc
    agents = data.get("gpu_agents", []) if isinstance(data, dict) else None
    if not isinstance(agents, list) or not all(isinstance(a, str) for a in agents):
        raise RuntimeError(f"本机容器设置 {path} 须为对象，gpu_agents 须为智能体标签的列表")
    return cfg.agent in agents


def _workspace_git(cfg: RunConfig) -> Path:
    """Pin Git metadata to a real directory before granting its native write rule.

    Codex canonicalizes explicit writable paths. A .git link could otherwise
    turn a workspace permission into permission to write its outside target.
    The nested bind keeps this directory from being replaced by agent tools.
    Claude uses the same layout; its sandbox keeps .git/hooks and .git/config
    read-only, so the controller creates the repository (init_workspace_git).
    """
    path = cfg.workspace_dir / '.git'
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir()
    except FileExistsError:
        pass
    info = path.lstat()
    reparse = getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
    if not stat.S_ISDIR(info.st_mode) or reparse or path.is_symlink():
        raise RuntimeError(f'工作区 .git 必须是真实目录，不能是链接、目录联接或 gitdir 文件：{path}；'
                           '未替换现有内容，请先在停用该工作区后处理仓库布局')
    return path


def init_workspace_git(cfg: RunConfig, name: str, log=print) -> None:
    """Claude 的沙箱让 .git/config 与 .git/hooks 保持只读，智能体自己 git init 写不了配置：工作区根目录还没有仓库
    （.git 是空目录）时，由主控以 agent 身份在沙箱外建好仓库并写入默认作者，之后智能体在沙箱里照常 add/commit。
    .git 里已有内容（已有仓库，或旧版沙箱留下的占位文件）时不动。Codex 的沙箱允许写 .git，由它自己建。"""
    try:
        if any((cfg.workspace_dir / '.git').iterdir()):
            return
    except OSError:
        return
    script = 'git init -q && git config user.name "$1" && git config user.email "$1@workspace.local"'
    result = docker("exec", "-u", "agent", "-w", "/workspace", name, "sh", "-c", script, "sh",
                    cfg.workspace_dir.name, check=False)
    if result.returncode:
        log(f"[container] 工作区 Git 仓库初始化失败（不影响试玩）：{(result.stderr or result.stdout).strip()[:200]}")
    else:
        log("[container] 已在工作区根目录建好 Git 仓库（/workspace/.git）")


def _mount_source(value):
    # Docker Desktop may expose the VM spelling of a Windows bind.
    if os.name == 'nt':
        match = re.fullmatch(r'/run/desktop/mnt/host/([A-Za-z])/(.*)', value.replace('\\', '/'))
        if match:
            value = match[1] + ':/' + match[2]
    return os.path.normcase(os.path.normpath(value))


def _git_mount_matches(cfg: RunConfig, mounts: list) -> bool:
    expected = {'/workspace': cfg.workspace_dir.resolve(),
                '/workspace/.git': (cfg.workspace_dir / '.git').resolve()}
    for destination, path in expected.items():
        found = [row for row in mounts if row.get('Destination') == destination]
        if (len(found) != 1 or found[0].get('Type') != 'bind' or found[0].get('RW') is not True
                or _mount_source(found[0].get('Source', '')) != _mount_source(str(path))):
            return False
    return not any(row.get('Destination', '').startswith('/workspace/.git/') for row in mounts)


def _agent_maps(cfg: RunConfig) -> Path | None:
    """直接调用 /sim 时一并只读挂到 /maps 的官方地图数据（sim/maps，不入库）：速通模式允许智能体读整章地图，
    容器里的模拟器据此跨房间推演、死亡后重生（它在 /sim 旁找不到 maps 时找上一级的 /maps）。"""
    from .sim_mode import agent_sim
    from .sim_relay import enabled
    maps = cfg.sim_dir.parent / 'maps'
    return maps if agent_sim(cfg) and not enabled(cfg) and maps.is_dir() else None


def _sim_mount_matches(cfg: RunConfig, mounts: list) -> bool:
    from .sim_mode import agent_sim
    from .sim_relay import RELAY_PATH, enabled, public_dir, volume
    found = [row for row in mounts if row.get('Destination') == '/sim' or row.get('Destination', '').startswith('/sim/')]
    relays = [row for row in mounts if row.get('Destination') == RELAY_PATH]
    maps = [row for row in mounts if row.get('Destination') == '/maps' or row.get('Destination', '').startswith('/maps/')]
    expected_maps = _agent_maps(cfg)
    if expected_maps is None:
        if maps:
            return False
    elif (len(maps) != 1 or maps[0].get('Destination') != '/maps' or maps[0].get('Type') != 'bind' or maps[0].get('RW') is not False
          or _mount_source(maps[0].get('Source', '')) != _mount_source(str(expected_maps.resolve()))):
        return False
    if enabled(cfg):
        if len(relays) != 1 or relays[0].get('Type') != 'volume' or relays[0].get('Name') != volume(cfg) or not relays[0].get('RW'):
            return False
        source = public_dir(cfg)
    else:
        if relays:
            return False
        if not agent_sim(cfg):
            return not found
        source = cfg.sim_dir
    return (len(found) == 1 and found[0].get('Destination') == '/sim' and found[0].get('Type') == 'bind'
            and found[0].get('RW') is False
            and _mount_source(found[0].get('Source', '')) == _mount_source(str(source.resolve())))


def _ref_mount_matches(cfg: RunConfig, mounts: list) -> bool:
    """参考工作区（/ref/<标签>）的只读挂载与本次设置一致；多出、缺少或可写都算变化（重建容器）。"""
    from .ref_workspace import MOUNT_ROOT, mounts as ref_mounts
    found = {row.get('Destination'): row for row in mounts
             if row.get('Destination') == MOUNT_ROOT or row.get('Destination', '').startswith(MOUNT_ROOT + '/')}
    expected = dict(ref_mounts(cfg))
    if found.keys() != expected.keys():
        return False
    return all(row.get('Type') == 'bind' and row.get('RW') is False
               and _mount_source(row.get('Source', '')) == _mount_source(str(expected[target]))
               for target, row in found.items())


def _codex_volume(cfg: RunConfig) -> str:
    return f'celeste-codex-{slug(cfg.workspace_dir.name)}'


def _prepare_context_volume(cfg: RunConfig, log=print) -> None:
    from .codex_container import context_config_snapshot
    volume = _codex_volume(cfg)
    volumes = docker('volume', 'ls', '--filter', f'name={volume}', '--format', '{{.Name}}')
    if volume not in volumes.stdout.splitlines() and (snapshot := context_config_snapshot(log)):
        # The volume retains the original snapshot even if docker run fails
        # before there is a container to retry.
        docker('volume', 'create', '--label', f'{CODEX_CONTEXT_CONFIG_LABEL}={snapshot}', volume)


def _create(cfg: RunConfig, name: str) -> None:
    workspace = cfg.workspace_dir
    workspace.mkdir(parents=True, exist_ok=True)
    (REPO_ROOT / "kb").mkdir(exist_ok=True)
    cfg.kb_dir.mkdir(parents=True, exist_ok=True)
    # --init：用 tini 作 1 号进程，回收沙箱留下的子进程，避免僵尸进程堆积
    args = ["run", "-d", "--init", "--name", name, "--hostname", "celeste-agent",
            "--cap-add", "NET_ADMIN", "--cap-add", "NET_RAW",
            "-e", f"MCP_PORT={cfg.mcp_port}",
            # 防火墙放行哪些模型服务：Anthropic 订阅只放行 Anthropic；第三方提供方只放行它自己的域名，不放行 Anthropic
            "-e", f"ALLOW_ANTHROPIC={'0' if cfg.engine == 'codex' or cfg.third_party else '1'}",
            "-e", f"PROVIDER_DOMAINS={' '.join(cfg.provider_domains)}",
            # 第三方提供方经宿主机上的网关接入时（例如 GPT），另外放行宿主机上网关的端口（需要 2026-10-24 之后构建的镜像）
            "-e", f"PROVIDER_HOST_PORTS={' '.join(str(p) for p in cfg.provider_host_ports)}",
            "-v", f"{workspace}:/workspace",
            "-v", f"{cfg.kb_dir}:/kb:ro",
            "-v", f"celeste-claude-{slug(cfg.workspace_dir.name)}:/home/agent/.claude",
            "--label", f"{LABEL}=agent"]
    git = _workspace_git(cfg)
    args += ['-v', f'{git}:/workspace/.git']
    if cfg.engine == 'codex':
        args += ['-v', f'{_codex_volume(cfg)}:/home/agent/.codex',
                 '-e', 'CODEX_HOME=/home/agent/.codex']
        if cfg.codex_player_login:
            args += ['-v', f'{PLAYER_LOGIN_VOLUME}:{PLAYER_LOGIN_MOUNT}',
                     '-e', 'CELESTE_CODEX_PLAYER_LOGIN=1']
    from .sim_mode import agent_sim
    from .sim_relay import RELAY_PATH, enabled, public_dir, volume
    if enabled(cfg):
        args += ['-v', f'{public_dir(cfg)}:/sim:ro', '-v', f'{volume(cfg)}:{RELAY_PATH}']
    elif agent_sim(cfg):
        args += ["-v", f"{cfg.sim_dir}:/sim:ro"]
        if (maps := _agent_maps(cfg)) is not None:
            args += ["-v", f"{maps}:/maps:ro"]
    from .ref_workspace import mounts as ref_mounts
    for target, source in ref_mounts(cfg):
        args += ['-v', f'{source}:{target}:ro']
    if cfg.seccomp_unconfined:
        args += ["--security-opt", "seccomp=unconfined"]
    if gpu_enabled(cfg):
        # 宿主的 NVIDIA 驱动由 Docker 直通（WSL2 下是 /dev/dxg 与 libcuda）；CELESTE_GPU=1 让入口脚本关掉 Bash 沙箱
        args += ["--gpus", "all", "-e", "CELESTE_GPU=1"]
    for key, value in _labels(cfg).items():
        args += ["--label", f"{key}={value}"]
    docker(*args, cfg.image)


def _save_tmp(name: str) -> tuple[Path, int]:
    """重建前把旧容器的 /tmp 打包到本机（docker cp 的 tar 保留属主与权限，套接字会被跳过）。失败就抛错、不重建。"""
    folder = _config.REPO_ROOT / "local" / "container_tmp"
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.tar"
    with open(archive, "wb") as out:
        result = subprocess.run([find_docker_exe(), "cp", f"{name}:/tmp", "-"], stdout=out, stderr=subprocess.PIPE,
                                timeout=900)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise RuntimeError(f"要重建容器 {name}，但没能先保存它的 /tmp（{detail}）；容器没有动")
    try:
        return archive, _tmp_file_count(archive)
    except (OSError, tarfile.TarError, ValueError) as exc:
        raise RuntimeError(f"旧容器的 /tmp 打包无法校验，容器没有动；已保留 {archive}：{exc}") from exc


def _tmp_file_count(archive: Path) -> int:
    def validate(name: str):
        path = PurePosixPath(name)
        if path.parts[:1] != ('tmp',) or '..' in path.parts:
            raise ValueError(f"归档路径不在 /tmp：{name}")
        return path

    def runtime_path(path: PurePosixPath) -> bool:
        return '/'.join(path.parts[:2]) in CODEX_TMP_RUNTIME

    count = 0
    with tarfile.open(archive) as tar:
        for member in tar:
            path = validate(member.name)
            if runtime_path(path):
                continue
            if member.islnk() and runtime_path(validate(member.linkname)):
                raise ValueError(f"归档硬链接指向 Codex 临时状态：{member.name}")
            if member.isfile() or member.islnk():
                count += 1
    return count


def _restore_tmp(name: str, archive: Path, expected: int, log=print) -> None:
    """在新容器内按归档恢复 UID/GID 和权限。Docker 的 stdin 导入会重映射为 root。"""
    command = ["exec", "-i", "--user", "0:0", name, "tar", "--numeric-owner", "--same-owner",
               "--strip-components=1", "--directory=/tmp", "--anchored",
               *(f"--exclude={path}" for path in CODEX_TMP_RUNTIME), "-xpf", "-"]
    hint = f"旧 /tmp 的打包保留在 {archive}；可将归档作为二进制标准输入重新执行 docker {' '.join(command)}"
    with open(archive, "rb") as source:
        result = subprocess.run([find_docker_exe(), *command], stdin=source,
                                stderr=subprocess.PIPE, timeout=900)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise RuntimeError(f"容器 {name} 已重建，但没能放回旧的 /tmp（{detail}）。{hint}")
    found = docker("exec", name, "sh", "-c", "find /tmp -type f | wc -l", check=False)
    try:
        count = int(found.stdout.strip())
    except ValueError:
        count = -1
    if count < expected:
        raise RuntimeError(f"容器 {name} 已重建，但新 /tmp 里只有 {count} 个文件（打包里有 {expected} 个）。{hint}")
    archive.unlink()
    log(f"[container] 旧容器 /tmp 的 {expected} 个文件已放回新容器")


def apply_cpu_limit(cfg: RunConfig, name: str, log=print) -> None:
    """探索模式：按可调参数 agent_cpus 限制容器能用的 CPU 核（cpuset，容器里 nproc 显示的就是这个数）；为空时用 Docker 的全部核。
    每次运行都重新设置（docker update 对运行中的容器生效），复用的容器也跟着这次的设置。"""
    info = docker("info", "--format", "{{.NCPU}}", check=False)
    try:
        total = max(1, int(info.stdout.strip()))
    except ValueError:
        log("[container] 读不到 Docker 的 CPU 核数，不限制容器的核数")
        return
    want = total if cfg.agent_cpus is None else min(int(cfg.agent_cpus), total)
    if cfg.agent_cpus is not None and cfg.agent_cpus > total:
        log(f"[container] Docker 只能用 {total} 个核，按 {total} 个限制（设置的是 {cfg.agent_cpus}）")
    result = docker("update", "--cpuset-cpus", "0" if want == 1 else f"0-{want - 1}", name, check=False)
    if result.returncode != 0:
        log(f"[container] 没能限制容器的 CPU 核数：{(result.stderr or result.stdout).strip()[:200]}")
        cfg.agent_cpus_effective = total
    else:
        cfg.agent_cpus_effective = want          # 提示词里写的最多可用核数
        log(f"[container] 智能体容器最多用 {want} 个 CPU 核")


def ensure_container(cfg: RunConfig, log=print) -> str:
    """返回已就绪（防火墙生效）的容器名；知识库先按当前环境生成。"""
    from .codex_container import ACCOUNT_AGENT, initialize_context_config
    from .kb_access import prepare_view
    from .sim_relay import enabled, prepare as prepare_sim_relay
    player_codex = cfg.engine == 'codex' and cfg.agent != ACCOUNT_AGENT
    prepare_view(cfg, log)
    image = docker("image", "inspect", "-f", "{{.Id}}", cfg.image, check=False)
    if image.returncode != 0:
        # Docker 引擎没起来时这条命令同样失败：先问一下引擎，别把"Docker Desktop 没开"说成找不到镜像
        engine = docker("version", "--format", "{{.Server.Version}}", check=False)
        if engine.returncode != 0:
            detail = (engine.stderr or engine.stdout).strip()[:200]
            raise RuntimeError(f"Docker 引擎没有运行（Docker Desktop 没有启动或还在启动），启动后再运行或续跑。{detail}")
        raise RuntimeError(f"找不到镜像 {cfg.image}，请先在仓库根目录执行：docker build -t {cfg.image} agent-container")
    if enabled(cfg):
        prepare_sim_relay(cfg)
    image_id = image.stdout.strip()
    # Reject an unsafe pre-existing layout before backing up/removing a container.
    _workspace_git(cfg)
    name = _run_container_name(cfg)
    inspect = docker("inspect", "-f", "{{.State.Running}}|{{.Image}}|{{json .Config.Labels}}|{{json .Mounts}}", name, check=False)
    if inspect.returncode == 0:
        running, container_image, labels, mounts = inspect.stdout.strip().split("|", 3)
        current = json.loads(labels or "{}") or {}
        mounted = json.loads(mounts or '[]')
        git_stale = not _git_mount_matches(cfg, mounted)
        player_mounts = [row for row in mounted if row.get('Destination') == PLAYER_LOGIN_MOUNT]
        expected_login = cfg.engine == 'codex' and cfg.codex_player_login
        login_stale = (len(player_mounts) != 1 or player_mounts[0].get('Type') != 'volume'
                       or player_mounts[0].get('Name') != PLAYER_LOGIN_VOLUME
                       or player_mounts[0].get('RW') is not True) if expected_login else bool(player_mounts)
        if login_stale:
            raise RuntimeError(f'容器 {name} 已使用另一种 Codex 登录方式，请使用新工作区标签')
        stale = not _sim_mount_matches(cfg, mounted) or not _ref_mount_matches(cfg, mounted) or git_stale or container_image != image_id or any(current.get(k, LABEL_DEFAULTS.get(k)) != v
                                                   for k, v in _labels(cfg).items())
        if stale:
            from .game_process import agent_label_busy
            if agent_label_busy(cfg.agent, cfg.knowledge_profile == "explore"):
                raise RuntimeError(f"容器 {name} 正在被另一个主控使用，没有重建它。两条控制线要用不同的智能体标签；请换一个标签，或等那边结束")
            log(f"[container] {name} 的镜像或配置已变化，重建（工作区、会话与 /tmp 保留）")
            archive, expected = _save_tmp(name)
            _workspace_git(cfg)  # A long /tmp backup must not hide a changed layout.
            docker("rm", "-f", name)
            try:
                _create(cfg, name)
            except Exception as exc:
                raise RuntimeError(f"重建容器 {name} 失败：{exc}；旧 /tmp 的打包保留在 {archive}") from exc
            _restore_tmp(name, archive, expected, log)
        elif running != "true":
            log(f"[container] 启动 {name}")
            docker("start", name)
    else:
        log(f"[container] 创建 {name}（工作区 {cfg.workspace_dir}）")
        if player_codex:
            _prepare_context_volume(cfg, log)
        _create(cfg, name)

    if cfg.knowledge_profile == "explore" or getattr(cfg, "mode", None) == "explore":
        apply_cpu_limit(cfg, name, log)       # 只在探索模式（提示词里写明最多可以用几个核）
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if docker("exec", name, "test", "-f", "/run/firewall-ready", check=False).returncode == 0:
            if player_codex:
                fmt = '{{with .Labels}}{{index . "' + CODEX_CONTEXT_CONFIG_LABEL + '"}}{{end}}'
                snapshot = docker('volume', 'inspect', '--format', fmt, _codex_volume(cfg)).stdout.strip()
                if snapshot:
                    initialize_context_config(name, snapshot)
            if cfg.engine != 'codex':
                init_workspace_git(cfg, name, log)
            return name
        if docker("exec", name, "test", "-f", "/run/firewall-failed", check=False).returncode == 0:
            logs = docker("logs", "--tail", "30", name, check=False)
            raise RuntimeError(f"容器防火墙设置失败：\n{logs.stdout}{logs.stderr}")
        time.sleep(0.5)
    raise RuntimeError(f"容器 {name} 在 60 秒内没有就绪")
