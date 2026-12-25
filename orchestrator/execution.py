"""Agent execution environments, independent of game policy and session transport."""
from dataclasses import dataclass
import json
from pathlib import PurePosixPath
import re


_LOGICAL_PATH = re.compile(r'(?<![\w./:])/(workspace|kb|sim)(?=/|[^\w./-]|$)')

@dataclass(frozen=True)
class WorkspaceCapabilities:
    agent_location: str
    workspace_read: bool
    workspace_write: bool
    program_location: str | None
    builtin_tools: bool = False

    @property
    def programs(self) -> bool:
        return self.program_location is not None

    @property
    def needs_container(self) -> bool:
        return self.agent_location == 'container' or self.program_location == 'container'

    def validate(self, *, programs=False, preparation=False):
        if programs and not self.programs:
            raise ValueError('工作区程序需要 container 工具通道；host Claude 会话没有程序工具')
        if preparation and not self.workspace_read:
            raise ValueError('当前执行器没有知识库读取工具，不能进行知识库准备')


class ContainerEnvironment:
    name = 'container'
    label = 'Docker 容器'
    capabilities = WorkspaceCapabilities('container', True, True, 'container', True)
    network = False
    subagents = False
    local_files = False
    codex_storage = 'container'
    claude_permission_mode = 'dontAsk'

    def prepare(self, cfg, log=print, *, provision=None):
        if provision is None:
            from .container import ensure_container
            provision = ensure_container
        return provision(cfg, log)

    def path(self, cfg, root, *parts):
        return str(PurePosixPath('/', root, *parts))

    def journal_path(self, cfg, path):
        return path

    def render_paths(self, cfg, text):
        return text

    def simulator_executable(self, cfg):
        return cfg.sim_dir / 'celeste-sim'

    def can_run_program(self, instance):
        return instance is not None

    def run_program(self, workspace, instance, command, timeout, *, env):
        from .sandbox import run_program
        return run_program(instance, command, timeout, env=env)

    def codex_thread(self, cfg, *, preflight=False):
        return {'cwd': '/tmp' if preflight else self.path(cfg, 'workspace'),
                'permissions': 'celeste-read' if preflight else 'celeste-write', 'approvalPolicy': 'never'}

    def verify_codex_thread(self, params, result):
        return (result.get('activePermissionProfile') or {}).get('id') == params['permissions']

    def codex_metadata(self, instance, path):
        from .codex_container import read_metadata
        return read_metadata(instance, path)

    def verify_codex_installation(self, instance, require_login):
        from .codex_container import ensure_runtime
        if not instance:
            raise RuntimeError('Codex 会话必须在智能体容器内运行；请先创建并登录该工作区的容器。')
        ensure_runtime(instance, require_login=require_login)

    def codex_initialization_error(self, code):
        from .codex_container import LOGIN_BUSY, CodexLoginBusy
        return CodexLoginBusy() if code == LOGIN_BUSY else None

    def codex_process_state(self, instance):
        from .codex_container import container_state
        return container_state(instance)

    def close_codex(self, instance, owner):
        from .codex_container import terminate_owned_server
        terminate_owned_server(instance, owner)

    def launch_codex(self, instance, owner, environment):
        from .codex_container import launch_command
        from .codex_rpc import process_options
        return launch_command(instance, owner, 'codex', 'app-server', '--listen', 'stdio://',
                              *process_options(container=True), environment=environment)

    def codex_file_tool(self, cfg, instance, operation, arguments, **options):
        from .codex_read import read_file, search_files
        if operation == 'read':
            return read_file(instance, arguments, **options)
        return search_files(instance, operation, arguments, **options)

    def launch_claude(self, cfg, instance, common, prompt_file, builtin, tools, credentials, limits, background):
        from .config import find_docker_exe
        from .container import gpu_enabled
        from .sim_mode import agent_sim
        mcp = json.dumps({'mcpServers': {'celeste': {
            'type': 'http', 'url': f'http://host.docker.internal:{cfg.mcp_port}/mcp'}}})
        return [
            find_docker_exe(), 'exec', '-i', '-u', 'agent', '-w', self.path(cfg, 'workspace'),
            *[arg for name in credentials for arg in ('-e', name)],
            '-e', 'MCP_TOOL_TIMEOUT=900000', '-e', 'MAX_MCP_OUTPUT_TOKENS=40000',
            *([] if background else ['-e', 'CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1']),
            # 开了显卡的容器（本机设置 gpu_agents）不带这个变量：Claude Code 见到它就强制用 bubblewrap 跑 Bash，不管托管配置的
            # sandbox.enabled，还把 enableWeakerNestedSandbox 当成关，在容器里 bwrap 改不了只读的 /proc/sys 而每条命令都失败；
            # 即使跑得起来，bwrap 的 --dev /dev 也会藏起显卡设备。代价：这类智能体的程序看得到登录令牌（DEPLOY 4.5 节第 6 步）。
            *([] if gpu_enabled(cfg) else ['-e', 'CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1']),
            '-e', f'BASH_DEFAULT_TIMEOUT_MS={limits[0]}', '-e', f'BASH_MAX_TIMEOUT_MS={limits[1]}',
            instance, 'claude', *common,
            '--restricted', '--add-dir', self.path(cfg, 'kb'),
            *(['--add-dir', self.path(cfg, 'sim')] if agent_sim(cfg) else []),
            '--tools', ','.join(builtin), '--mcp-config', mcp, '--allowedTools', *builtin, *tools,
            '--append-system-prompt', prompt_file.read_text(encoding='utf-8'),
        ]


class HostEnvironment:
    name = 'host'
    label = '本机'
    capabilities = WorkspaceCapabilities('host', True, True, 'host', True)
    network = True
    subagents = True
    local_files = True
    codex_storage = 'host'
    claude_permission_mode = 'bypassPermissions'

    def prepare(self, cfg, log=print, *, provision=None):
        from .kb_access import prepare_view
        cfg.workspace_dir.mkdir(parents=True, exist_ok=True)
        prepare_view(cfg)
        return None

    def path(self, cfg, root, *parts):
        directory = getattr(cfg, root + '_dir')
        return directory.joinpath(*parts).resolve().as_posix()

    def render_paths(self, cfg, text):
        return _LOGICAL_PATH.sub(lambda match: self.path(cfg, match[1]), text)

    def journal_path(self, cfg, path):
        from pathlib import Path
        if not isinstance(path, str) or not path:
            return path
        actual = Path(path)
        if not actual.is_absolute():
            return path
        actual = actual.resolve()
        for root in ('workspace', 'kb', 'sim'):
            directory = getattr(cfg, root + '_dir').resolve()
            if actual.is_relative_to(directory):
                return str(PurePosixPath('/', root, *actual.relative_to(directory).parts))
        return path

    def simulator_executable(self, cfg):
        import os
        return cfg.sim_dir / ('celeste-sim.exe' if os.name == 'nt' else 'celeste-sim')

    def can_run_program(self, instance):
        return self.capabilities.programs

    def run_program(self, workspace, instance, command, timeout, *, env):
        from .sandbox import run_host_program
        return run_host_program(workspace, command, timeout, env=env)

    def codex_thread(self, cfg, *, preflight=False):
        return {'cwd': self.path(cfg, 'workspace'), 'sandbox': 'read-only' if preflight else 'danger-full-access',
                'approvalPolicy': 'never'}

    def verify_codex_thread(self, params, result):
        expected = 'readOnly' if params['sandbox'] == 'read-only' else 'dangerFullAccess'
        return (result.get('sandbox') or {}).get('type') == expected

    def codex_metadata(self, instance, path):
        import json
        from pathlib import Path
        with Path(path).open(encoding='utf-8') as stream:
            for line in stream:
                row = json.loads(line)
                if row.get('type') == 'session_meta':
                    return row['payload']
        raise ValueError('本机会话记录缺少工具登记元数据')

    def verify_codex_installation(self, instance, require_login):
        from .codex_rpc import codex_executable
        codex_executable()

    def codex_initialization_error(self, code):
        return None

    def codex_process_state(self, instance):
        return None

    def close_codex(self, instance, owner):
        pass

    def launch_codex(self, instance, owner, environment):
        from .codex_rpc import codex_executable
        return [codex_executable(), 'app-server', '--listen', 'stdio://']

    def codex_file_tool(self, cfg, instance, operation, arguments, **options):
        from .codex_host_files import file_tool
        return file_tool(cfg, operation, arguments, **options)

    def launch_claude(self, cfg, instance, common, prompt_file, builtin, tools, credentials, limits, background):
        from .config import find_claude_exe
        config_file = prompt_file.with_name('mcp.json')
        host_mcp = {'type': 'http', 'url': f'http://127.0.0.1:{cfg.mcp_port}/mcp'}
        if token := getattr(cfg, '_host_retry_token', None):
            host_mcp['headers'] = {'X-Celeste-Host-Retry': token}
        config_file.write_text(json.dumps({'mcpServers': {'celeste': host_mcp}}), encoding='utf-8')
        return [find_claude_exe(), *common, *([] if self.capabilities.builtin_tools else ['--tools', '']),
                '--mcp-config', str(config_file), '--allowedTools', *tools, '--system-prompt-file', str(prompt_file)]


class LegacyClaudeHost(HostEnvironment):
    name = 'claude-game-tools-only'
    capabilities = WorkspaceCapabilities('host', False, False, None)
    subagents = False
    local_files = False
    claude_permission_mode = 'dontAsk'
    path = ContainerEnvironment.path
    render_paths = ContainerEnvironment.render_paths

    def prepare(self, cfg, log=print, *, provision=None):
        return None


class CodexMaintenanceHost(HostEnvironment):
    """A read/control client for a desktop-owned thread or a maintenance job."""
    name = 'host-maintenance'

    def launch_codex(self, instance, owner, environment):
        from .codex_rpc import process_options
        return [*super().launch_codex(instance, owner, environment), *process_options()]


ENVIRONMENTS = {env.name: env for env in (ContainerEnvironment(), HostEnvironment())}
_LEGACY_CLAUDE = LegacyClaudeHost()


def environment_form_options():
    return [{'id': 'container', 'label': ContainerEnvironment.label},
            *({'id': 'env:' + name, 'label': env.label} for name, env in ENVIRONMENTS.items() if name != 'container'),
            {'id': 'host', 'label': '旧版兼容（仅游戏工具）'}]


def environment_form_value(value):
    if value in ('container', 'host'):
        return None
    if isinstance(value, str) and value.startswith('env:') and value[4:] in ENVIRONMENTS:
        return value[4:]
    raise ValueError('未知的运行环境')


def execution_environment(cfg, *, engine=None):
    if name := getattr(cfg, 'environment', None):
        try:
            return ENVIRONMENTS[name]
        except KeyError:
            raise ValueError(f'未知执行环境：{name}') from None
    if getattr(cfg, 'external_player', None):
        return ENVIRONMENTS['host']
    engine = engine or getattr(cfg, 'engine', 'claude')
    legacy = getattr(cfg, 'runtime', 'container')
    if legacy not in ENVIRONMENTS or engine not in {'codex', 'claude'}:
        raise ValueError(f'未知执行环境：{engine}/{legacy}')
    # Before environment selection existed, --runtime host on Codex still used
    # Docker. Preserve that meaning when reading existing run/profile settings.
    if legacy == 'host' and engine == 'claude':
        return _LEGACY_CLAUDE
    return ENVIRONMENTS['container']


def workspace_capabilities(cfg) -> WorkspaceCapabilities:
    return execution_environment(cfg).capabilities


def workspace_reference(cfg, workspace, *parts):
    environment = execution_environment(cfg)
    if environment.local_files and workspace is not None:
        return workspace.joinpath(*parts).as_posix()
    return environment.path(cfg, 'workspace', *parts)
