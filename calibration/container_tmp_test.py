"""配置变了要重建智能体容器时，旧容器的 /tmp（智能体常把程序放在 /tmp/claude-<uid>）先打包到本机，
新容器建好后原样放回；保存失败就不重建，放回失败就报错并保留打包。"""
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator import container
from orchestrator.config import RunConfig


def tar_bytes(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.uid = info.gid = 1500
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class FakeDocker:
    def __init__(self, tmp_files, found=None, save_fails=False, labels=None, mounts=None, image='sha:old'):
        self.archive = tar_bytes(tmp_files)
        self.found = len(tmp_files) if found is None else found
        self.save_fails = save_fails
        self.labels, self.mounts, self.image = labels or {}, mounts or [], image
        self.calls, self.restored = [], None

    def docker(self, *args, check=True, timeout=120):
        self.calls.append(args)
        out = ""
        if args[:2] == ("image", "inspect"):
            out = "sha:new"
        elif args[0] == "inspect":
            out = f'true|{self.image}|{json.dumps(self.labels)}|{json.dumps(self.mounts)}'
        elif args[0] == "info":
            out = "24"
        elif args[0] == "exec" and "find /tmp -type f | wc -l" in args:
            out = str(self.found)
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    def run(self, argv, stdout=None, stdin=None, stderr=None, timeout=None):
        self.calls.append(tuple(argv[1:]))
        if argv[1:3] == ["exec", "-i"]:
            self.restored = stdin.read()
            return SimpleNamespace(returncode=0, stderr=b"")
        if self.save_fails:
            return SimpleNamespace(returncode=1, stderr=b"no such container")
        stdout.write(self.archive)
        return SimpleNamespace(returncode=0, stderr=b"")


class CarryTmpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.cfg = RunConfig(agent="carry", save="s", model="m", knowledge_profile="explore")

    def ensure(self, fake):
        created = []
        with patch.object(container, "docker", fake.docker), patch.object(container.subprocess, "run", fake.run), \
             patch.object(container, "find_docker_exe", lambda: "docker"), \
             patch("orchestrator.config.REPO_ROOT", self.root), \
             patch("orchestrator.kb_access.KB_ROOT", self.root / 'kb'), \
             patch.object(container, "_create", lambda cfg, name: created.append(name) or fake.calls.append(("create",))):
            name = container.ensure_container(self.cfg, log=lambda *_: None)
        return name, created

    def order(self, fake):
        return [{"cp": "save", "exec": "restore"}.get(c[0], c[0]) for c in fake.calls
                if c[0] in {"cp", "rm", "create"} or c[:2] == ("exec", "-i")]

    def test_rebuild_carries_tmp_over(self):
        fake = FakeDocker({"tmp/claude-1500/bs/bsearch.py": b"print(1)\n", "tmp/claude-1500/reg/csim.py": b"x = 1\n"})
        name, created = self.ensure(fake)
        self.assertEqual(created, [name])
        self.assertEqual(self.order(fake), ["save", "rm", "create", "restore"])   # 先存再删，建好再放回
        self.assertEqual(fake.restored, fake.archive)
        self.assertEqual(list((self.root / "local" / "container_tmp").iterdir()), [])  # 核对无误后删掉本机打包

    def test_a_container_used_by_another_controller_is_not_rebuilt(self):
        fake = FakeDocker({"tmp/a.py": b"1"})
        with patch("orchestrator.lines.mutex_exists", return_value=True), self.assertRaisesRegex(RuntimeError, "正在被另一个主控使用"):
            self.ensure(fake)
        self.assertEqual(self.order(fake), [])

    def test_save_failure_leaves_the_container_alone(self):
        fake = FakeDocker({"tmp/a.py": b"1"}, save_fails=True)
        with self.assertRaises(RuntimeError):
            self.ensure(fake)
        self.assertNotIn("rm", self.order(fake))

    def test_short_restore_keeps_the_archive(self):
        fake = FakeDocker({"tmp/a.py": b"1", "tmp/b.py": b"2"}, found=1)
        with self.assertRaisesRegex(RuntimeError, "打包保留在"):
            self.ensure(fake)
        kept = list((self.root / "local" / "container_tmp").iterdir())
        self.assertEqual(len(kept), 1)
        with tarfile.open(kept[0]) as tar:
            self.assertEqual(sorted(m.name for m in tar), ["tmp/a.py", "tmp/b.py"])

    def test_rebuild_uses_original_ownership_and_omits_only_codex_runtime_paths(self):
        fake = FakeDocker({"tmp/codex-daemon-1500/old": b"a",
                           "tmp/codex-bwrap-synthetic-mount-targets-1500/lock": b"b",
                           "tmp/codex-daemon-1500-notes/plan.py": b"c",
                           "tmp/claude-1500/search.py": b"d"}, found=2)
        name, _ = self.ensure(fake)
        restore = next(c for c in fake.calls if c[:2] == ("exec", "-i"))
        self.assertEqual(restore[:6], ("exec", "-i", "--user", "0:0", name, "tar"))
        self.assertIn("--numeric-owner", restore)
        self.assertIn("--same-owner", restore)
        self.assertIn("-xpf", restore)
        self.assertIn("--directory=/tmp", restore)
        self.assertIn("--anchored", restore)
        self.assertEqual({arg for arg in restore if arg.startswith("--exclude=")},
                         {"--exclude=tmp/codex-daemon-1500", "--exclude=tmp/codex-bwrap-synthetic-mount-targets-1500"})
        self.assertEqual(fake.restored, fake.archive)

    def test_archive_outside_tmp_is_rejected_before_rebuild(self):
        fake = FakeDocker({"tmp/../workspace/script.py": b"x"})
        with self.assertRaisesRegex(RuntimeError, "归档路径不在 /tmp"):
            self.ensure(fake)
        self.assertEqual(self.order(fake), ["save"])

    def test_hard_link_into_omitted_runtime_state_keeps_old_container(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            link = tarfile.TarInfo("tmp/keep")
            link.type = tarfile.LNKTYPE
            link.linkname = "tmp/codex-daemon-1500/old"
            tar.addfile(link)
        fake = FakeDocker({})
        fake.archive = buffer.getvalue()
        with self.assertRaisesRegex(RuntimeError, "归档硬链接指向 Codex 临时状态"):
            self.ensure(fake)
        self.assertEqual(self.order(fake), ["save"])

    def matching_labels(self):
        with patch('orchestrator.config.REPO_ROOT', self.root):
            return container._labels(self.cfg)

    def test_matching_labels_do_not_hide_exposed_simulator_mount(self):
        for destination in ('/sim', '/sim/private'):
            with self.subTest(destination=destination):
                fake = FakeDocker({'tmp/search.py': b'print(1)\n'}, image='sha:new',
                                  labels=self.matching_labels(),
                                  mounts=[{'Destination': destination, 'Source': '/private/simulator'}])
                self.assertEqual(fake.labels['celeste-ai-play.sim'], '0')   # Claude 没开模拟器
                name, created = self.ensure(fake)
                self.assertEqual(created, [name])
                self.assertEqual(self.order(fake), ['save', 'rm', 'create', 'restore'])
                self.assertEqual(fake.restored, fake.archive)

    def test_exposed_simulator_is_not_removed_when_tmp_backup_fails(self):
        fake = FakeDocker({'tmp/search.py': b'print(1)\n'}, save_fails=True, image='sha:new',
                          labels=self.matching_labels(), mounts=[{'Destination': '/sim'}])
        with self.assertRaises(RuntimeError):
            self.ensure(fake)
        self.assertEqual(self.order(fake), ['save'])

    def test_matching_container_without_simulator_mount_is_reused(self):
        fake = FakeDocker({}, image='sha:new', labels=self.matching_labels(),
                          mounts=[*self.git_mounts(), {'Destination': '/kb'}])
        _, created = self.ensure(fake)
        self.assertEqual(created, [])
        self.assertEqual(self.order(fake), [])

    def test_claude_workspace_git_mount_and_controller_init(self):
        # 两个执行器都把 /workspace/.git 单独挂载；Claude 的沙箱写不了 .git/config，空 .git 由主控建仓库
        self.assertEqual(self.cfg.engine, 'claude')
        self.assertEqual(self.matching_labels()['celeste-ai-play.git_mount'], 'workspace-dir-v1')
        missing = FakeDocker({'tmp/keep': b'yes'}, image='sha:new', labels=self.matching_labels(),
                             mounts=[self.git_mounts()[0]])
        name, created = self.ensure(missing)
        self.assertEqual(created, [name])
        inits = [call for call in missing.calls if call[:1] == ('exec',) and 'git init -q' in ' '.join(call)]
        self.assertEqual(len(inits), 1)
        self.assertIn('-u', inits[0])
        self.assertEqual(inits[0][-1], self.cfg.workspace_dir.name)
        with patch('orchestrator.config.REPO_ROOT', self.root):
            (self.cfg.workspace_dir / '.git' / 'HEAD').write_text('ref: refs/heads/master\n', encoding='utf-8')
        again = FakeDocker({}, image='sha:new', labels=self.matching_labels(), mounts=self.git_mounts())
        self.ensure(again)
        self.assertFalse([call for call in again.calls if 'git init -q' in ' '.join(call)])   # 已有内容就不动

    def test_claude_simulator_mount_follows_the_run_switch(self):
        # 不限额直接调用 /sim（Claude）：/sim 已挂且标签相同就复用；标签相同却没挂（不该发生）也要重建补上；
        # 开了限额改由主控预测，不挂 /sim
        from dataclasses import replace
        cfg = self.cfg
        try:
            self.cfg = replace(cfg, sim=True)
            labels = self.matching_labels()
            self.assertEqual(labels['celeste-ai-play.sim'], '1')
            with patch('orchestrator.config.REPO_ROOT', self.root):
                sim_mount = {'Destination': '/sim', 'Source': str(self.cfg.sim_dir.resolve()), 'Type': 'bind', 'RW': False}
            mounted = FakeDocker({}, image='sha:new', labels=labels,
                                 mounts=[*self.git_mounts(), sim_mount])
            _, created = self.ensure(mounted)
            self.assertEqual(created, [])
            missing = FakeDocker({'tmp/search.py': b'print(1)\n'}, image='sha:new', labels=labels,
                                 mounts=self.git_mounts())
            name, created = self.ensure(missing)
            self.assertEqual(created, [name])
            self.cfg = replace(cfg, sim=True, pause_limit=True)
            self.assertEqual(self.matching_labels()['celeste-ai-play.sim'], '0')
            exposed = FakeDocker({'tmp/keep': b'yes'}, image='sha:new', labels=self.matching_labels(),
                                 mounts=[*self.git_mounts(), {'Destination': '/sim'}])
            name, created = self.ensure(exposed)
            self.assertEqual(created, [name])
        finally:
            self.cfg = cfg

    def test_turning_on_the_gpu_rebuilds_but_old_containers_without_the_label_are_reused(self):
        # 本机设置给这个智能体开了显卡，旧容器（没有 gpus 标签）要按重建流程带上 --gpus；没开的旧容器照旧复用
        old = {k: v for k, v in self.matching_labels().items() if k != 'celeste-ai-play.gpus'}
        reuse = FakeDocker({}, image='sha:new', labels=old, mounts=self.git_mounts())
        _, created = self.ensure(reuse)
        self.assertEqual(created, [])
        (self.root / 'configs').mkdir(exist_ok=True)
        (self.root / 'configs' / 'local.container.json').write_text(
            json.dumps({'gpu_agents': [self.cfg.agent]}), encoding='utf-8')
        rebuild = FakeDocker({'tmp/search': b'1'}, image='sha:new', labels=old, mounts=self.git_mounts())
        name, created = self.ensure(rebuild)
        self.assertEqual(created, [name])
        self.assertEqual(self.order(rebuild), ['save', 'rm', 'create', 'restore'])

    def test_old_simulator_capability_label_requires_safe_rebuild(self):
        labels = self.matching_labels()
        labels['celeste-ai-play.sim'] = '1'
        fake = FakeDocker({'tmp/search.py': b'print(1)\n'}, image='sha:new', labels=labels)
        name, created = self.ensure(fake)
        self.assertEqual(created, [name])
        self.assertEqual(self.order(fake), ['save', 'rm', 'create', 'restore'])

    def git_mounts(self):
        with patch('orchestrator.config.REPO_ROOT', self.root):
            workspace = self.cfg.workspace_dir.resolve()
        return [{'Destination': destination, 'Source': str(source), 'Type': 'bind', 'RW': True}
                for destination, source in [('/workspace', workspace), ('/workspace/.git', workspace / '.git')]]

    def test_codex_git_mount_is_checked_even_when_labels_match(self):
        self.cfg.engine = 'codex'
        for damage in ('missing', 'source', 'readonly', 'volume', 'nested', 'duplicate'):
            with self.subTest(damage=damage):
                mounts = self.git_mounts()
                if damage == 'missing':
                    mounts.pop()
                elif damage == 'source':
                    mounts[-1]['Source'] = str(self.root / 'elsewhere')
                elif damage == 'readonly':
                    mounts[-1]['RW'] = False
                elif damage == 'volume':
                    mounts[-1]['Type'] = 'volume'
                elif damage == 'nested':
                    mounts.append({'Destination': '/workspace/.git/hooks'})
                else:
                    mounts.append(dict(mounts[-1]))
                fake = FakeDocker({'tmp/keep.py': b'keep'}, image='sha:new',
                                  labels=self.matching_labels(), mounts=mounts)
                name, created = self.ensure(fake)
                self.assertEqual(created, [name])
                self.assertEqual(self.order(fake), ['save', 'rm', 'create', 'restore'])
                self.assertEqual(fake.restored, fake.archive)

    def test_codex_matching_git_mount_is_reused(self):
        self.cfg.engine = 'codex'
        fake = FakeDocker({}, image='sha:new', labels=self.matching_labels(), mounts=self.git_mounts())
        self.assertEqual(self.ensure(fake)[1], [])
        self.assertEqual(self.order(fake), [])

    @unittest.skipUnless(os.name == 'nt', 'Docker Desktop drive mapping is Windows-only')
    def test_desktop_git_mount_spelling_reuses_only_the_same_directory(self):
        self.cfg.engine = 'codex'
        mounts = self.git_mounts()
        for row in mounts:
            path = Path(row['Source'])
            row['Source'] = '/run/desktop/mnt/host/' + path.drive[0].lower() + '/' + path.as_posix()[3:]
        fake = FakeDocker({}, image='sha:new', labels=self.matching_labels(), mounts=mounts)
        self.assertEqual(self.ensure(fake)[1], [])
        mounts[-1]['Source'] += '-different'
        fake = FakeDocker({'tmp/keep': b'yes'}, image='sha:new', labels=self.matching_labels(), mounts=mounts)
        self.assertTrue(self.ensure(fake)[1])
        self.assertEqual(self.order(fake), ['save', 'rm', 'create', 'restore'])

    def test_codex_gitdir_file_is_rejected_before_backup_or_removal(self):
        self.cfg.engine = 'codex'
        git = Path(self.git_mounts()[-1]['Source'])
        git.parent.mkdir(parents=True)
        git.write_text('gitdir: /outside\n', encoding='utf-8')
        fake = FakeDocker({'tmp/keep': b'yes'})
        with self.assertRaisesRegex(RuntimeError, '真实目录'):
            self.ensure(fake)
        self.assertEqual(self.order(fake), [])
        self.assertEqual(git.read_text(encoding='utf-8'), 'gitdir: /outside\n')

    def test_codex_git_replacement_during_backup_preserves_container_and_archive(self):
        self.cfg.engine = 'codex'
        git = Path(self.git_mounts()[-1]['Source'])
        fake = FakeDocker({'tmp/keep': b'yes'})
        original_run = fake.run

        def backup_then_replace(*args, **kwargs):
            result = original_run(*args, **kwargs)
            git.rmdir()
            git.write_text('gitdir: /outside\n', encoding='utf-8')
            return result

        fake.run = backup_then_replace
        with self.assertRaisesRegex(RuntimeError, '真实目录'):
            self.ensure(fake)
        self.assertEqual(self.order(fake), ['save'])
        kept = list((self.root / 'local/container_tmp').iterdir())
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_bytes(), fake.archive)

    def test_codex_git_symlink_is_rejected_without_touching_its_target(self):
        self.cfg.engine = 'codex'
        git = Path(self.git_mounts()[-1]['Source'])
        git.parent.mkdir(parents=True)
        target = self.root / 'outside'
        target.mkdir()
        (target / 'keep').write_text('untouched', encoding='utf-8')
        try:
            git.symlink_to(target, target_is_directory=True)
        except OSError as error:
            self.skipTest(f'Host cannot create symlink: {error}')
        fake = FakeDocker({'tmp/keep': b'yes'})
        with self.assertRaisesRegex(RuntimeError, '真实目录'):
            self.ensure(fake)
        self.assertEqual(self.order(fake), [])
        self.assertEqual((target / 'keep').read_text(encoding='utf-8'), 'untouched')

    @unittest.skipUnless(os.name == 'nt', 'Windows directory junction regression')
    def test_codex_git_junction_during_backup_keeps_archive_and_target(self):
        self.cfg.engine = 'codex'
        git = Path(self.git_mounts()[-1]['Source'])
        target = self.root / 'junction-outside'
        target.mkdir()
        (target / 'keep').write_text('untouched', encoding='utf-8')
        fake = FakeDocker({'tmp/keep': b'yes'})
        original_run = fake.run
        run_host = subprocess.run

        def backup_then_link(*args, **kwargs):
            result = original_run(*args, **kwargs)
            git.rmdir()
            # cmd prints in the console code page (GBK here), not UTF-8: never let decoding drop the output.
            linked = run_host(['cmd', '/c', 'mklink', '/J', str(git), str(target)],
                              capture_output=True, text=True, errors='replace', timeout=10)
            self.assertEqual(linked.returncode, 0, linked.stdout + linked.stderr)
            return result

        fake.run = backup_then_link
        with self.assertRaisesRegex(RuntimeError, '真实目录'):
            self.ensure(fake)
        self.assertEqual(self.order(fake), ['save'])
        kept = list((self.root / 'local/container_tmp').iterdir())
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_bytes(), fake.archive)
        self.assertEqual((target / 'keep').read_text(encoding='utf-8'), 'untouched')



class DockerEngineTests(unittest.TestCase):
    """Docker 引擎没起来时 docker image inspect 也会失败：要报引擎没运行，不能说成找不到镜像。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.cfg = RunConfig(agent="engine", save="s", model="m")

    def ensure(self, docker):
        with patch.object(container, "docker", docker), patch.object(container, "find_docker_exe", lambda: "docker"), \
             patch("orchestrator.config.REPO_ROOT", self.root), patch("orchestrator.kb_access.KB_ROOT", self.root / 'kb'):
            return container.ensure_container(self.cfg, log=lambda *_: None)

    def test_engine_not_running_is_not_reported_as_missing_image(self):
        down = 'failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine'

        def docker(*args, check=True, timeout=120):
            return SimpleNamespace(returncode=1, stdout='', stderr=down)

        with self.assertRaises(RuntimeError) as caught:
            self.ensure(docker)
        self.assertIn('Docker 引擎没有运行', str(caught.exception))
        self.assertIn(down, str(caught.exception))
        self.assertNotIn('找不到镜像', str(caught.exception))

    def test_missing_image_with_engine_running_still_says_so(self):
        def docker(*args, check=True, timeout=120):
            if args[:2] == ('image', 'inspect'):
                return SimpleNamespace(returncode=1, stdout='', stderr='Error: No such image: celeste-agent:0.1')
            return SimpleNamespace(returncode=0, stdout='29.0.1', stderr='')

        with self.assertRaisesRegex(RuntimeError, '找不到镜像 celeste-agent:0.1'):
            self.ensure(docker)


if __name__ == "__main__":
    unittest.main()
