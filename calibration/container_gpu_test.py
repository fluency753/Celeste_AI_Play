"""容器显卡：本机设置 configs/local.container.json 的 gpu_agents 列出的智能体（Claude 执行器）用 --gpus all 建容器，
入口脚本据 CELESTE_GPU=1 关掉 Claude Code 的 Bash 沙箱（它的 bwrap --dev /dev 会藏起显卡设备）；镜像带 CUDA 编译器。"""
import json
import tempfile
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch

from orchestrator import container
from orchestrator.config import RunConfig

ROOT = Path(__file__).resolve().parents[1]


def load_gpu_settings():
    spec = spec_from_file_location('_test_gpu_settings', ROOT / 'agent-container' / 'gpu_settings.py')
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ContainerGpuTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / 'configs').mkdir()

    def settings(self, value):
        (self.root / 'configs' / 'local.container.json').write_text(
            value if isinstance(value, str) else json.dumps(value), encoding='utf-8')

    def create(self, cfg):
        with patch('orchestrator.config.REPO_ROOT', self.root), \
             patch.object(container, 'REPO_ROOT', self.root), patch.object(container, 'docker') as docker:
            container._create(cfg, 'fixture')
            labels = container._labels(cfg)
        return list(docker.call_args.args), labels

    def test_listed_claude_agent_gets_the_gpu_and_others_do_not(self):
        cfg = RunConfig(agent='gpu-agent', save='s', model='m')
        args, labels = self.create(cfg)              # 没有本机设置：不开
        self.assertNotIn('--gpus', args)
        self.assertNotIn('CELESTE_GPU=1', args)
        self.assertEqual(labels['celeste-ai-play.gpus'], '0')

        self.settings({'gpu_agents': ['gpu-agent']})
        args, labels = self.create(cfg)
        at = args.index('--gpus')
        self.assertEqual(args[at + 1], 'all')
        self.assertEqual(args[at + 2:at + 4], ['-e', 'CELESTE_GPU=1'])
        self.assertEqual(labels['celeste-ai-play.gpus'], 'all')

        other = RunConfig(agent='someone-else', save='s', model='m')
        args, labels = self.create(other)
        self.assertNotIn('--gpus', args)
        self.assertEqual(labels['celeste-ai-play.gpus'], '0')

        codex = RunConfig(agent='gpu-agent', save='s', model='m', engine='codex')
        codex.provider_info = {'allowed_domains': ['chatgpt.com']}
        args, labels = self.create(codex)            # Codex 有自己的沙箱，这里不开
        self.assertNotIn('--gpus', args)
        self.assertEqual(labels['celeste-ai-play.gpus'], '0')

    def test_malformed_settings_are_reported_instead_of_ignored(self):
        cfg = RunConfig(agent='gpu-agent', save='s', model='m')
        for value in ('{not json', {'gpu_agents': 'gpu-agent'}, ['gpu-agent']):
            with self.subTest(value=value):
                self.settings(value)
                with patch('orchestrator.config.REPO_ROOT', self.root), self.assertRaisesRegex(RuntimeError, 'local.container.json'):
                    container.gpu_enabled(cfg)

    def test_entrypoint_helper_turns_off_only_the_bash_sandbox(self):
        module = load_gpu_settings()
        original = json.loads((ROOT / 'agent-container' / 'managed-settings.json').read_text(encoding='utf-8'))
        path = self.root / 'managed-settings.json'
        path.write_text(json.dumps(original, ensure_ascii=False, indent=1), encoding='utf-8')
        self.assertTrue(module.disable_bash_sandbox(str(path)))
        changed = json.loads(path.read_text(encoding='utf-8'))
        self.assertIs(changed['sandbox']['enabled'], False)
        expected = json.loads(json.dumps(original))
        expected['sandbox']['enabled'] = False
        self.assertEqual(changed, expected)          # 拒绝联网工具、钩子门禁等其余各项原样保留
        # orchestrator.verify 按这段文字核对"禁止退出沙箱"的托管配置
        self.assertIn('"allowUnsandboxedCommands": false', path.read_text(encoding='utf-8'))
        self.assertFalse(module.disable_bash_sandbox(str(path)))    # 容器每次启动都会再调一次
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith('.managed-settings-')], [])

    def test_gpu_agent_claude_is_launched_without_forced_subprocess_sandbox(self):
        # CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1 会强制 Claude Code 用 bubblewrap 跑 Bash（不管 sandbox.enabled），
        # 在容器里 bwrap 写不了只读的 /proc/sys，每条 Bash 都失败；开了显卡的智能体不能带它，其余照旧带
        from orchestrator.execution import ContainerEnvironment
        prompt = self.root / 'prompt.md'
        prompt.write_text('prompt', encoding='utf-8')

        def argv(agent):
            cfg = RunConfig(agent=agent, save='s', model='m')
            with patch('orchestrator.config.REPO_ROOT', self.root), \
                 patch('orchestrator.config.find_docker_exe', return_value='docker'):
                return ContainerEnvironment().launch_claude(cfg, 'fixture', [], prompt, ['Bash'], [],
                                                            ['CLAUDE_CODE_OAUTH_TOKEN'], (1000, 2000), True)

        self.assertIn('CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1', argv('gpu-agent'))     # 没有本机设置
        self.settings({'gpu_agents': ['gpu-agent']})
        gpu = argv('gpu-agent')
        self.assertNotIn('CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1', gpu)
        self.assertEqual(gpu[gpu.index('claude') - 1], 'fixture')                 # 其余参数不变
        self.assertIn('--restricted', gpu)
        self.assertIn('CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1', argv('someone-else'))

    def test_image_and_entrypoint_wire_the_gpu_setting(self):
        entry = (ROOT / 'agent-container' / 'entrypoint.sh').read_text(encoding='utf-8')
        guard = entry.index('if [ "${CELESTE_GPU:-}" = 1 ]; then')
        self.assertIn('gpu_settings.py /etc/claude-code/managed-settings.json', entry[guard:guard + 200])
        self.assertLess(guard, entry.index('init-firewall.sh'))    # 先改配置，再写就绪标记，主控才会启动智能体
        dockerfile = (ROOT / 'agent-container' / 'Dockerfile').read_text(encoding='utf-8')
        self.assertIn('COPY gpu_settings.py /usr/local/lib/celeste/gpu_settings.py', dockerfile)
        self.assertIn('cuda-nvcc-13-5', dockerfile)
        self.assertIn('ENV PATH=/usr/local/cuda-13.5/bin:$PATH', dockerfile)

    def test_image_ships_checksummed_dotnet_sdk(self):
        # 镜像自带 .NET 8 SDK（容器离线，智能体不能自己装）；包按固定校验和下载，不随上游变化
        dockerfile = (ROOT / 'agent-container' / 'Dockerfile').read_text(encoding='utf-8')
        stage = dockerfile.index('FROM scratch AS dotnet-sdk')
        self.assertLess(stage, dockerfile.index('FROM node:'))              # 下载阶段在前，压缩包不进主镜像的层
        self.assertRegex(dockerfile[stage:dockerfile.index('FROM node:')],
                         r'ADD --checksum=sha256:[0-9a-f]{64} \\\n\s+https://builds\.dotnet\.microsoft\.com/')
        start = dockerfile.index('RUN --mount=type=bind,from=dotnet-sdk,')
        block = dockerfile[start:dockerfile.index('# 托管配置', start)]
        self.assertIn('sha512sum -c -', block)
        self.assertIn('ln -s /opt/dotnet/dotnet /usr/local/bin/dotnet', block)
        self.assertIn('ENV DOTNET_ROOT=/opt/dotnet', block)
        self.assertLess(start, dockerfile.index('useradd -m -s /bin/bash -u 1500 agent'))   # root 装好，agent 只读可用


if __name__ == '__main__':
    unittest.main()
