"""Runtime adapters for the complete prepare → chat → play lifecycle."""
from dataclasses import dataclass
import json
import os
import re

from .config import REPO_ROOT, RunConfig, load_provider, load_api_key, load_dotenv
from .efforts import normalize_efforts
from .execution import workspace_capabilities
from .session_store import load_json


@dataclass(frozen=True)
class Runtime:
    engine: str
    label: str
    fast: bool = False
    mcp: bool = True
    telemetry_source: str = 'claude_stream_json'
    default_model: str = 'opus'
    default_effort: str = 'high'
    default_knowledge: str = 'full'

    def workspace(self, cfg):
        if cfg.engine != self.engine:
            raise ValueError('执行器与配置不一致')
        return workspace_capabilities(cfg)

    def providers(self):
        if self.engine == 'codex':
            return [{'id':'codex','label':self.label}]
        from . import config as _config  # 按模块属性取路径：测试可以换成临时目录
        names = set()
        for path in (_config.PROVIDERS, _config.LOCAL_PROVIDERS):
            try:
                data = load_json(path, encoding='utf-8-sig')
            except (OSError, ValueError):
                continue   # 与 load_provider 相同：读不出的文件跳过（本机覆盖手改坏了也不至于整个下拉框读不出来）
            if isinstance(data, dict):
                names.update(k for k,v in data.items() if not k.startswith('_') and isinstance(v,dict))
        rows = []
        for name in sorted(names):
            info = load_provider(name)
            # status 不是 ready：尚未实测（控制台在下拉框下面提示，主控开跑前也会提示）
            rows.append({'id':name, 'label':info.get('label',name), 'status':str(info.get('status') or 'ready')})
        return rows

    def configure(self, cfg, provider=None):
        cfg.engine = self.engine
        if self.engine == 'codex' and not getattr(cfg, 'environment', None):
            cfg.runtime = 'host' if getattr(cfg, 'external_player', None) else 'container'
        cfg.provider = 'codex' if self.engine == 'codex' else provider or 'anthropic'
        if not isinstance(cfg.provider, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,60}', cfg.provider):
            raise ValueError('提供方标识无效')
        try:
            if self.engine == 'codex':
                # configs/codex.json（label、images、default_effort、allowed_domains、按模型叠加的 models）
                from .model_profile import codex_settings
                cfg.provider_info = codex_settings()
            else:
                cfg.provider_info = load_provider(cfg.provider)
        except SystemExit as exc:
            raise ValueError(str(exc)) from exc
        return cfg

    def effort_default(self):
        """新运行没指定推理强度时用的档位：Codex 取 configs/codex.json 的 default_effort。"""
        if self.engine == 'codex':
            from .model_profile import codex_settings
            return codex_settings()['default_effort']
        return self.default_effort

    def token(self, cfg):
        if self.engine == 'codex':
            return ''
        if cfg.third_party:
            try:
                return load_api_key(cfg.provider_info)
            except SystemExit as exc:
                raise ValueError(str(exc)) from exc
        token = os.environ.get('CLAUDE_CODE_OAUTH_TOKEN') or load_dotenv(REPO_ROOT / '.env').get('CLAUDE_CODE_OAUTH_TOKEN')
        if not token:
            raise ValueError('缺少 CLAUDE_CODE_OAUTH_TOKEN，请先配置 Claude 登录令牌。')
        return token

    def models(self, provider=None, *, refresh=False):
        if self.engine == 'codex':
            from .model_catalog import load_models
            from .model_profile import codex_settings, positive_tokens
            catalog = load_models(refresh=refresh)
            overrides = {row['id']: row for row in codex_settings()['models']}
            for row in catalog['models']:
                extra = overrides.get(row['id']) or {}
                if isinstance(extra.get('label'), str) and extra['label'].strip():
                    row['label'] = extra['label'].strip()[:60]
                if positive_tokens(extra.get('context_limit')):
                    row['context_limit'] = positive_tokens(extra['context_limit'])
            # 模型档案里写了、目录里已经没有的模型：跳过，控制台提示（换了 Codex 版本或登录后常见）
            listed = {row['id'] for row in catalog['models']}
            catalog['unknown_profiles'] = [ident for ident in overrides if ident not in listed]
            return catalog
        try:
            info = load_provider(provider or 'anthropic')
        except SystemExit as exc:
            raise ValueError(str(exc)) from exc
        rows = info.get('models') or []
        models = []
        for row in rows:
            if not isinstance(row, dict) or not re.fullmatch(r'[A-Za-z0-9._:/-]{1,100}', str(row.get('id', ''))):
                continue
            efforts = normalize_efforts(row.get('efforts'))
            if efforts:
                from .model_profile import positive_tokens, row_thought, valid_autocompact
                thought = {k: v for k, v in row_thought(row).items() if v is not None}
                models.append({'id':row['id'], 'label':row.get('label', row['id']), 'description':row.get('description',''),
                               'efforts':efforts, 'default_effort':row.get('default_effort') if row.get('default_effort') in efforts
                               else self.default_effort if self.default_effort in efforts else efforts[0],
                               # 模型档案（docs/开发/设置分层.md）：控制台按它标出压缩窗口的默认值与来源
                               **({'autocompact': valid_autocompact(row.get('autocompact'))}
                                  if valid_autocompact(row.get('autocompact')) else {}),
                               **({'context_limit': positive_tokens(row.get('context_limit'))}
                                  if positive_tokens(row.get('context_limit')) else {}),
                               **({'thought': thought} if thought else {})})   # 控制台标在思考字数的可调参数上
        if not models:
            raise ValueError('该提供方未配置模型列表，请在 configs/local.providers.json 的 models 中添加模型。')
        return {'models':models, 'default_model':models[0]['id'], 'source':'provider_config',
                'autocompact': valid_autocompact(info.get('autocompact'))}

    def resolve(self, model, effort, provider=None):
        if self.engine == 'codex':
            from .model_catalog import resolve_selection
            return resolve_selection(model, effort)
        catalog = self.models(provider)
        selected = next((m for m in catalog['models'] if m['id'] == (model or catalog['default_model'])), None)
        if not selected or effort not in selected['efforts']:
            raise ValueError('模型或推理强度不在该执行器的可选列表中，请刷新后重新选择。')
        return selected['id'], effort

    def runner(self, cfg, directory, session, metrics, container, study=None, token=None, **options):
        if self.engine == 'codex':
            from .codex_agent import CodexRunner
            return CodexRunner(cfg, directory, session, metrics, container, study, **options)
        from .agent import ClaudeRunner
        options.pop('game_server', None)
        return ClaudeRunner(cfg, directory, session, metrics, self.token(cfg) if token is None else token, container, study, **options)

    def archived(self, ident, root=None, *, state=None):
        if self.engine != 'codex':
            return False
        if state and state.get('session_storage') == 'container':
            return bool(state.get('archived'))
        from pathlib import Path
        return any(ident in path.name for path in (root or Path.home()/'.codex/archived_sessions').glob('*.jsonl'))


RUNTIMES = {r.engine:r for r in (Runtime('codex', 'Codex', fast=True, mcp=False, telemetry_source='codex_app_server',
                                       default_model='', default_effort='medium', default_knowledge='explore'),
                               Runtime('claude', 'Claude Code'))}


def runtime(engine):
    if not isinstance(engine, str) or engine not in RUNTIMES:
        raise ValueError('未知执行器：' + str(engine))
    return RUNTIMES[engine]


def configured_runtimes():
    return [{'id':adapter.engine+':'+provider['id'], 'engine':adapter.engine, 'provider':provider['id'],
             'label':adapter.label+' · '+provider['label'], 'fast':adapter.fast, 'status':provider.get('status', 'ready')}
            for adapter in RUNTIMES.values() for provider in adapter.providers()]


def config_from_state(state, metrics=None):
    cfg = RunConfig(agent=state['agent'], save=state.get('save',''), model=state.get('requested_model') or state['model'],
                    effort=(metrics or {}).get('effort') or state['effort'],
                    knowledge_profile=state.get('knowledge_profile','explore'), runtime=state.get('runtime','container'))
    cfg.mcp_port = state.get('mcp_port', cfg.mcp_port)
    cfg.external_player = state.get('external_player')
    cfg.environment = state.get('environment')
    cfg.codex_player_login = state.get('codex_player_login') is True
    cfg.play_scope = state.get('play_scope', 'chapter')
    from .play_scope import completion_policy
    cfg.completion_policy = completion_policy(cfg.play_scope, state.get('completion_policy'))
    if cfg.play_scope == 'map_task':
        from .map_task import validate_task
        cfg.map_task = validate_task(state.get('map_task'))
    cfg.visited_maps = state.get('visited_maps')
    cfg.save_slot = state.get('save_slot')
    cfg.cutscene_mode = state.get('cutscene_mode', 'auto')
    # 挂给智能体的 /kb 与原运行相同（否则唤起会话时容器标签对不上，会被重建）
    cfg.kb_deny = list(state.get('kb_deny') or [])
    cfg.kb_allow = list(state.get('kb_allow') or [])
    cfg.kb_required = dict(state.get('kb_required') or {})
    cfg.kb_extra = str(state.get('kb_extra') or '')
    # 原运行用的配置（没记的是本机原有设置）：提示词修改与个人追加要求在唤起的会话里也从它读（chat.py 激活）
    from .profiles import check, kb_overlay_for, state_profile
    cfg.profile = state_profile(state)
    try:
        cfg.kb_overlay = kb_overlay_for(check(cfg.profile))
    except ValueError:
        cfg.kb_overlay = ''            # 配置已被删除：唤起会话时 activate 会报错
    from .action_policy import configure, permissions_from_state
    from .modes import MODE_OF_KNOWLEDGE, SPEEDRUN
    cfg.full_control = (state.get('mode') or MODE_OF_KNOWLEDGE.get(state.get('knowledge_profile', 'full'), SPEEDRUN)) == SPEEDRUN
    configure(cfg, permissions_from_state(state))
    cfg.allow_detour = bool(state.get('allow_detour', False)) and cfg.play_scope not in ('visited', 'map_task')
    runtime(state['engine']).configure(cfg, state.get('provider'))
    from .model_profile import restore_profile
    restore_profile(cfg, state)
    return cfg
