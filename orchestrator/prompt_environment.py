"""Render tool references from the actual executor capability contract."""
import re

from .execution import execution_environment, workspace_capabilities


# 主控可能登记的全部游戏工具。Claude Code 的放行名单（agent.GAME_TOOLS）也由它生成
GAME_NAMES = ('observe', 'act', 'narrate', 'set_effort', 'stop_run', 'finish_goal', 'request_map_entry', 'exit_level',
              'cutscene', 'simulate', 'travel', 'goto_room', 'practice_savestate', 'start_speedrun_recording',
              'switch_target', 'console_command')


def tool_name(cfg, name):
    if getattr(cfg, 'engine', 'claude') != 'codex':
        return name
    if name in GAME_NAMES:
        if getattr(cfg, 'external_player', None):
            return 'mcp__celeste_host__' + name
        return 'celeste_' + name
    return {'Read': 'read', 'Glob': 'glob', 'Grep': 'grep',
            'Write': 'apply_patch', 'Edit': 'apply_patch', 'Bash': '原生 Shell'}.get(name, name)


SIM_BLOCK = re.compile(r'^<!-- sim:(direct|controller) -->[ \t]*\r?\n(.*?)^<!-- /sim -->[ \t]*(?:\r?\n|\Z)',
                       re.M | re.S)


def select_sim_blocks(text, variant):
    """知识库里只适用于一种预置模拟器提供方式的段落（sim_mode.kb_variant）：`<!-- sim:direct -->`（直接调用 /sim）
    或 `<!-- sim:controller -->`（经主控 simulate 限额预测）… `<!-- /sim -->`，标记各占一行；生成视图时只留当前这一种。"""
    return SIM_BLOCK.sub(lambda m: m[2] if m[1] == variant else '', text)


def render_tool_references(text, cfg, *, legacy=True):
    """Resolve standalone capability names, preserving paths and explicit prefixes.

    Shared templates (including local overrides) use capability names. Personal
    additions and tool arguments are never passed through this renderer.
    """
    names = (*GAME_NAMES, 'Read', 'Write', 'Edit', 'Bash', 'Glob', 'Grep')
    text = re.sub(r'\{tool:(' + '|'.join(names) + r')\}', lambda m: tool_name(cfg, m[1]), text)
    if not legacy:
        return text
    alternatives = '|'.join(names)
    groups = r'(?<![A-Za-z0-9_/.-])(?:' + alternatives + r')(?:/(?:' + alternatives + r'))+(?![A-Za-z0-9_/.-])'
    pattern = r'(?<![A-Za-z0-9_/.:{-])(' + alternatives + r')(?![A-Za-z0-9_/.-])'
    def prose(piece):
        piece = re.sub(groups, lambda m: '/'.join(tool_name(cfg, name) for name in m[0].split('/')), piece)
        return re.sub(pattern, lambda m: tool_name(cfg, m[0]), piece)
    # Old prose overrides remain compatible; JSON/string values and fenced programs are data.
    protected = r'(```[\s\S]*?```|~~~[\s\S]*?~~~|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')'
    return ''.join(piece if i % 2 else prose(piece) for i, piece in enumerate(re.split(protected, text)))


def environment_instructions(cfg):
    workspace = workspace_capabilities(cfg)
    environment = execution_environment(cfg)
    if not workspace.workspace_read:
        return '当前只有游戏工具，没有文件或程序工具；按观测与工具说明操作。'
    if environment.local_files:
        directory = environment.path(cfg, 'workspace')
        kb = environment.path(cfg, 'kb')
        simulator = (' 预置模拟器目录 ' + environment.path(cfg, 'sim') + '。') if getattr(cfg, 'sim', False) else ''
        if getattr(cfg, 'external_player', None):
            files = '使用本机原生文件和程序工具。'
        elif getattr(cfg, 'engine', 'claude') == 'claude':
            files = '使用本机原生 Read 和 Bash，按上述目录对应指南里的 /workspace、/kb 和 /sim。必读进度按 Read 的实际结果计量。'
        else:
            files = ('可用原生 Shell 和编辑工具。专用 read、glob、grep 也接受工作区和知识库的本机路径，'
                     '兼容 /workspace 和 /kb 路径。必读进度按 read 的实际接收回执计量。')
        return (f'本机工作目录 {directory}，知识库目录 {kb}。{simulator}' + files
                + '文件访问、网络和子代理沿用当前本机应用设置。游戏操作遵守本次主控状态与权限。')
    if getattr(cfg, 'engine', 'claude') == 'codex':
        tools = ('必读计量只认专用 read，Shell 读文件不计准备进度；工作区读写和程序始终可用。'
                 '旧会话工具名以恢复通知为准。图像通过当前轮附件送达，核对帧号与标签。')
    else:
        tools = ('必读计量只认专用 Read，Bash 读文件不计准备进度；工作区读写和程序始终可用。'
                 '图像通过工具的图像内容送达。')
    return ('工作目录 /workspace，文件与程序均在断网容器内。' + tools
            + '程序遵守沙箱和单次时限，游戏操作遵守当前试玩状态与权限；不另连桥接或服务，不启动子智能体；不输出内部推理或图像编码。')


def reference_path(cfg, name):
    """Return a mounted optional reference, or None when it is unavailable."""
    if not workspace_capabilities(cfg).workspace_read:
        return None
    from .kb_access import KB_ROOT
    from . import kb_layout
    environment = execution_environment(cfg)
    rel = kb_layout.TOOL_REFERENCES.get(name, 'shared/tools/'+name)
    if getattr(cfg, '_kb_bound_view', None) is not None:
        manifest = kb_layout.read_manifest(cfg.kb_dir)
        return environment.path(cfg, 'kb', rel) if manifest and rel in manifest['hashes'] else None
    if kb_layout.enabled(KB_ROOT):
        old = kb_layout.SHARED_ALIASES.get(rel, ())
        aliases = (*old, *('explore/'+path for path in old))
        deny = set(getattr(cfg, 'kb_deny', None) or [])
        if (not (KB_ROOT/rel).is_file() or deny.intersection((rel, *aliases))
                or any(rel.startswith(path + '/') for path in deny)):
            return None
        return environment.path(cfg, 'kb', rel)
    rel = ('help/' if getattr(cfg, 'mode', 'speedrun') == 'explore' else 'explore/help/') + name
    if rel in (getattr(cfg, 'kb_deny', None) or []):
        return None
    if not (cfg.kb_source / rel).is_file():
        return None
    return environment.path(cfg, 'kb', rel)
