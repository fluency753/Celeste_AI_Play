"""参考工作区：其他智能体的工作区只读挂到容器的 /ref/<标签>；挂载变化时重建容器，续跑与聊天沿用原设置。
不启动 Docker、游戏或模型（docker 调用用替身记录参数）。"""
import json
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import chapter_plan_test as plans
from orchestrator import container
from orchestrator.config import RunConfig
from orchestrator.metrics import Metrics
from orchestrator.ref_workspace import resolve


class RefWorkspaceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for target in ('orchestrator.config.REPO_ROOT',):
            context = patch(target, self.root)
            context.start()
            self.addCleanup(context.stop)
        (self.root / 'workspaces' / 'opus5.5-speedrun2' / 'tools').mkdir(parents=True)
        self.cfg = RunConfig(agent='opus5.5-tas', save='opus5.5', model='opus', knowledge_profile='full')

    def test_tags_must_name_another_existing_workspace(self):
        self.assertEqual(resolve(self.cfg, ['opus5.5-speedrun2', 'opus5.5-speedrun2']), ['opus5.5-speedrun2'])
        self.cfg.workspace_dir.mkdir(parents=True)
        for bad, message in (('opus5.5-tas', '自己的工作区'), ('missing', '找不到'), ('../kb', '无效'), ('..', '无效'),
                             ('a/b', '无效')):
            with self.subTest(tag=bad), self.assertRaisesRegex(ValueError, message):
                resolve(self.cfg, [bad])

    def test_container_mounts_reference_read_only_and_rebuilds_on_change(self):
        self.cfg.ref_workspaces = ['opus5.5-speedrun2']
        source = (self.root / 'workspaces' / 'opus5.5-speedrun2').resolve()
        with patch.object(container, 'REPO_ROOT', self.root), patch.object(container, 'docker') as docker:
            container._create(self.cfg, 'fixture')
        self.assertIn(f'{source}:/ref/opus5.5-speedrun2:ro', docker.call_args.args)
        mount = {'Destination': '/ref/opus5.5-speedrun2', 'Type': 'bind', 'Source': str(source), 'RW': False}
        self.assertTrue(container._ref_mount_matches(self.cfg, [mount]))
        self.assertFalse(container._ref_mount_matches(self.cfg, [{**mount, 'RW': True}]))
        self.assertFalse(container._ref_mount_matches(self.cfg, []))
        self.assertFalse(container._ref_mount_matches(self.cfg, [mount, {**mount, 'Destination': '/ref/other'}]))
        self.cfg.ref_workspaces = []
        self.assertFalse(container._ref_mount_matches(self.cfg, [mount]))
        self.assertTrue(container._ref_mount_matches(self.cfg, []))
        with patch.object(container, 'REPO_ROOT', self.root), patch.object(container, 'docker') as docker:
            container._create(self.cfg, 'fixture')
        self.assertFalse(any(':/ref/' in str(arg) for arg in docker.call_args.args))

    def test_cli_requires_container_and_resume_keeps_references(self):
        from orchestrator.run import write_run_state
        cfg, _ = plans.ResumeExtensionTests.parse(None, self.root, '--no-agent', '--no-record', '--runtime', 'container',
                                                  '--ref-workspace', 'opus5.5-speedrun2')
        self.assertEqual(cfg.ref_workspaces, ['opus5.5-speedrun2'])
        for argv in (('--runtime', 'host', '--ref-workspace', 'opus5.5-speedrun2'),
                     ('--runtime', 'container', '--ref-workspace', 'missing')):
            with self.subTest(argv=argv), self.assertRaises(SystemExit), patch.object(sys, 'stderr'):
                plans.ResumeExtensionTests.parse(None, self.root, '--no-agent', '--no-record', *argv)
        write_run_state(self.root, cfg, 'session', None)
        self.assertEqual(json.loads((self.root / 'run_state.json').read_text(encoding='utf-8'))['ref_workspaces'],
                         ['opus5.5-speedrun2'])
        run = plans.ResumeExtensionTests.make_run(None, self.root, [[1, 0, None]], [],
                                                  {'runtime': 'container', 'ref_workspaces': ['opus5.5-speedrun2']})
        cfg, _ = plans.ResumeExtensionTests.parse(None, self.root, '--resume', str(run))
        self.assertEqual(cfg.ref_workspaces, ['opus5.5-speedrun2'])


class RefWorkspacePromptTests(unittest.TestCase):
    def test_prompt_names_the_mount_only_when_set(self):
        from orchestrator.prompting import play_prompt
        cfg = RunConfig(agent='opus5.5-tas', save='opus5.5', model='opus', runtime='container',
                        knowledge_profile='full', sim=False)
        self.assertNotIn('/ref/', play_prompt(cfg))
        cfg.ref_workspaces = ['opus5.5-speedrun2']
        text = play_prompt(cfg)
        self.assertIn('`/ref/opus5.5-speedrun2`', text)
        self.assertIn('只读', text)


class RefWorkspaceChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_keeps_the_reference_mount(self):
        from orchestrator.chat import chat
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as repo:
            root, repo = Path(tmp), Path(repo)
            (repo / 'kb').mkdir()
            (repo / 'workspaces' / 'opus5.5-speedrun2').mkdir(parents=True)
            state = {'agent': 'opus5.5-tas', 'save': 'test', 'model': 'model', 'effort': 'medium', 'engine': 'claude',
                     'provider': 'anthropic', 'session_id': 'original', 'mode': 'speedrun',
                     'knowledge_profile': 'full', 'runtime': 'container', 'ref_workspaces': ['opus5.5-speedrun2']}
            (root / 'run_state.json').write_text(json.dumps(state), encoding='utf-8')
            (root / 'summary.json').write_text('{"completed":true}', encoding='utf-8')
            Metrics(root / 'metrics.json', 'test', 'model', 'medium', 600)
            runner = SimpleNamespace(run=AsyncMock())

            @asynccontextmanager
            async def host(cfg, directory, metrics, container_name, **options):
                yield runner

            with patch('orchestrator.config.REPO_ROOT', repo), patch('orchestrator.kb_access.KB_ROOT', repo / 'kb'), \
                 patch('orchestrator.chat.ensure_container', return_value='offline') as ensure, \
                 patch('orchestrator.chat.host_runner', host), \
                 patch('orchestrator.runtimes.Runtime.token', return_value='test'):
                await chat(root)
            self.assertEqual(ensure.call_args.args[0].ref_workspaces, ['opus5.5-speedrun2'])


if __name__ == '__main__':
    unittest.main()
