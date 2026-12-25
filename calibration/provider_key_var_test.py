"""第三方提供方的密钥变量（key_var）：Anthropic 官方接口按 API 密钥计费时，密钥以 ANTHROPIC_API_KEY 交给容器里的
Claude Code（请求头 x-api-key），其余兼容接口照旧用 ANTHROPIC_AUTH_TOKEN（Bearer）；订阅令牌都不传。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator.agent import ClaudeRunner  # noqa: E402
from orchestrator.config import KEY_VARS, REPO_ROOT, RunConfig, provider_key_var  # noqa: E402
from orchestrator.metrics import Metrics  # noqa: E402
from orchestrator.run import check_provider  # noqa: E402

SECRET = 'sk-test-not-a-real-key'


def runner(root: Path, info: dict, provider: str = 'anthropic-api', model: str = 'claude-fable-5-2'):
    cfg = RunConfig(agent='keyvar-test', save='test', model=model, runtime='host')
    cfg.provider, cfg.provider_info = provider, info
    metrics = Metrics(root / 'metrics.json', 'keyvar-test', model, 'high', 600)
    return ClaudeRunner(cfg, root, SimpleNamespace(done=False, done_reason=''), metrics, SECRET)


class KeyVarTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_default_is_bearer_token(self):
        self.assertEqual(provider_key_var({'name': 'x'}), 'ANTHROPIC_AUTH_TOKEN')
        r = runner(self.root, {'label': 'DeepSeek', 'base_url': 'https://example.invalid'}, provider='deepseek')
        self.addCleanup(r.close_events)
        env = r._provider_env()
        self.assertEqual(env['ANTHROPIC_AUTH_TOKEN'], SECRET)
        self.assertNotIn('ANTHROPIC_API_KEY', env)
        self.assertNotIn('CLAUDE_CODE_OAUTH_TOKEN', r._credential_names())

    def test_api_key_var_passes_x_api_key_variable_only(self):
        info = {'label': 'Anthropic API', 'base_url': 'https://api.anthropic.com', 'key_var': 'ANTHROPIC_API_KEY'}
        r = runner(self.root, info)
        self.addCleanup(r.close_events)
        env = r._provider_env()
        self.assertEqual(env['ANTHROPIC_API_KEY'], SECRET)
        self.assertNotIn('ANTHROPIC_AUTH_TOKEN', env)
        self.assertEqual(env['ANTHROPIC_BASE_URL'], 'https://api.anthropic.com')
        names = r._credential_names()
        self.assertIn('ANTHROPIC_API_KEY', names)
        self.assertNotIn('CLAUDE_CODE_OAUTH_TOKEN', names)
        self.assertNotIn('ANTHROPIC_AUTH_TOKEN', names)
        self.assertEqual(r._model_name(), 'claude-fable-5-2')

    def test_unknown_key_var_is_refused_before_launch(self):
        bad = {'name': 'x', 'label': 'X', 'base_url': 'https://example.invalid', 'key_var': 'CLAUDE_CODE_OAUTH_TOKEN'}
        with self.assertRaisesRegex(SystemExit, 'key_var'):
            provider_key_var(bad)
        with self.assertRaisesRegex(SystemExit, 'key_var'):
            check_provider(bad)
        self.assertEqual(KEY_VARS, ('ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_KEY'))

    def test_builtin_anthropic_api_provider(self):
        data = json.loads((REPO_ROOT / 'configs' / 'providers.json').read_text(encoding='utf-8'))
        info = data['anthropic-api']
        self.assertEqual(info['base_url'], 'https://api.anthropic.com')
        self.assertEqual(info['allowed_domains'], ['api.anthropic.com'])
        self.assertEqual(info['key_var'], 'ANTHROPIC_API_KEY')
        self.assertEqual(info['auth'], 'api_key')
        self.assertFalse(info['key_file'])                       # 密钥文件只写在本机覆盖里
        self.assertIn('claude-fable-5-2', [m['id'] for m in info['models']])
        self.assertNotIn('ANTHROPIC_API_KEY', info.get('env', {}))
        self.assertNotIn('ANTHROPIC_AUTH_TOKEN', info.get('env', {}))


if __name__ == '__main__':
    unittest.main()
