"""CLI controllers hold the same controller mutex as background hosts, and every controller that runs an agent
holds its agent label; simulated mutexes except for one two-process check on Windows."""
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from orchestrator import background, chat, game_process, preparation, run
from orchestrator.game_process import CONTROLLER_MUTEX, ERROR_ALREADY_EXISTS, hold_cli_controller_lease

ROOT = Path(__file__).resolve().parents[1]


class FakeKernel:
    """Named-mutex boundary: existing names report ERROR_ALREADY_EXISTS like CreateMutexW."""
    def __init__(self, existing=0):
        self.existing = existing      # number of upcoming calls that find the name already present
        self.created, self.closed = [], []
        self.error = 0

    def last_error(self):
        return self.error

    def CreateMutexW(self, security, owner, name):
        handle = 1000 + len(self.created)
        self.created.append(name)
        self.error = ERROR_ALREADY_EXISTS if self.existing else 0
        self.existing = max(0, self.existing - 1)
        return handle

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True


class ControllerLeaseTests(unittest.TestCase):
    def test_background_host_child_does_not_reacquire_the_hosts_lease(self):
        kernel = FakeKernel(existing=99)
        self.assertIsNone(hold_cli_controller_lease({'CELESTE_CONTROLLER_HOST': r'C:\repo\local\background\x'},
                                                    kernel=kernel, last_error=kernel.last_error))
        self.assertEqual(kernel.created, [])

    def test_cli_controller_holds_the_shared_mutex_until_exit(self):
        kernel = FakeKernel()
        handle = hold_cli_controller_lease({}, kernel=kernel, last_error=kernel.last_error)
        self.assertEqual(kernel.created, [CONTROLLER_MUTEX])
        self.assertEqual(kernel.closed, [])          # retained for the process lifetime
        self.assertIsNotNone(handle)

    def test_second_controller_is_refused_and_releases_its_probe_handle(self):
        kernel = FakeKernel(existing=99)
        with self.assertRaisesRegex(RuntimeError, '已有主控'):
            hold_cli_controller_lease({}, kernel=kernel, last_error=kernel.last_error, attempts=3, delay=0)
        self.assertEqual(len(kernel.created), 3)
        self.assertEqual(len(kernel.closed), 3)

    def test_transient_existence_check_by_another_tool_is_tolerated(self):
        kernel = FakeKernel(existing=1)
        handle = hold_cli_controller_lease({}, kernel=kernel, last_error=kernel.last_error, attempts=3, delay=0)
        self.assertEqual(len(kernel.created), 2)
        self.assertEqual(kernel.closed, [1000])
        self.assertEqual(handle, 1001)

    def test_cli_entry_point_claims_the_lease_before_main(self):
        from orchestrator import run
        with patch('orchestrator.game_process.hold_cli_controller_lease', side_effect=RuntimeError('已有主控在运行')), \
             self.assertRaisesRegex(SystemExit, '已有主控'):
            run.claim_controller_lease()
        tree = ast.parse(Path(run.__file__).read_text(encoding='utf-8'))
        block = next(node for node in tree.body if isinstance(node, ast.If) and 'main' in ast.unparse(node.test)
                     and '__name__' in ast.unparse(node.test))
        calls = [ast.unparse(node.func) for node in ast.walk(block) if isinstance(node, ast.Call)]
        self.assertLess(calls.index('claim_controller_lease'), calls.index('main'))

    def test_an_unreadable_resume_directory_is_explained_before_the_lease(self):
        # 拿锁之前就要从原运行读端口：目录写错或文件坏了时，要说清是哪个目录、怎么了，不能只报 Errno
        with tempfile.TemporaryDirectory() as folder:
            for name, content, expected in (('missing', None, '里找不到 run_state.json（只能续跑带 run_state.json 的运行）'),
                                            ('broken', '{"agent": "x"', '的 run_state.json 读不出来'),
                                            ('foreign', '[]', '的 run_state.json 内容不对')):
                directory = Path(folder) / name
                directory.mkdir()
                if content is not None:
                    (directory / 'run_state.json').write_text(content, encoding='utf-8')
                for argument in (['--resume', str(directory)], [f'--resume={directory}']):
                    with self.subTest(name=name, argument=argument[0][:9]), \
                            patch.object(sys, 'argv', ['orchestrator.run', '--agent', 'x', *argument]), \
                            patch('orchestrator.game_process.hold_cli_controller_lease') as lease, \
                            self.assertRaises(SystemExit) as refused:
                        run.claim_controller_lease()
                    self.assertIn(f'--resume：{directory} {expected}', str(refused.exception))
                    lease.assert_not_called()


class AgentLabelTests(unittest.TestCase):
    """标签和模式相同的两个主控用的是同一个容器；端口不同时后来的那个会把容器重建，关掉前一个正在用的智能体。"""
    def setUp(self):
        self.enterContext(patch.object(game_process, '_agent_labels', {}, create=True))

    def hold(self, agent, explore, taken=()):
        class Kernel(FakeKernel):
            def CreateMutexW(self, security, owner, name):
                self.existing = int(name in taken)
                return super().CreateMutexW(security, owner, name)
        kernel = Kernel()
        game_process.hold_agent_label(agent, explore, kernel=kernel, last_error=kernel.last_error, attempts=2, delay=0)
        return kernel

    def test_a_label_in_use_is_refused_while_other_labels_and_modes_are_free(self):
        taken = {'Local\\celeste-agent-shared-explore'}
        with self.assertRaisesRegex(RuntimeError, '智能体标签 shared 正在被另一个主控使用'):
            self.hold('shared', True, taken)
        with self.assertRaisesRegex(RuntimeError, 'Shared'):       # Windows 上只差大小写也是同一个工作区
            self.hold('Shared', True, taken)
        self.assertEqual(self.hold('shared', False, taken).created, ['Local\\celeste-agent-shared'])
        self.assertEqual(self.hold('another', True, taken).created, ['Local\\celeste-agent-another-explore'])

    def test_a_held_label_is_kept_and_does_not_block_its_own_controller(self):
        kernel = self.hold('mine', True)
        self.assertEqual(kernel.closed, [])                        # 一直拿到进程退出
        with patch('orchestrator.lines.mutex_exists', return_value=True):
            self.assertFalse(game_process.agent_label_busy('mine', True))
            self.assertTrue(game_process.agent_label_busy('theirs', True))
        self.assertEqual(self.hold('mine', True, {'Local\\celeste-agent-mine-explore'}).created, [])

    def test_play_preparation_and_chat_stop_before_doing_anything_when_the_label_is_in_use(self):
        busy = patch('orchestrator.game_process.hold_agent_label', side_effect=RuntimeError('标签正在被另一个主控使用'), create=True)
        cfg = SimpleNamespace(agent='shared', knowledge_profile='explore')
        with busy as hold, patch.object(run, 'parse_args', return_value=(cfg, SimpleNamespace(no_agent=False))), \
             patch.object(run, '_main') as play, self.assertRaisesRegex(SystemExit, '正在被另一个主控使用'):
            run.main(run.claim_agent_label)
        hold.assert_called_once_with('shared', True)
        play.assert_not_called()
        with busy as hold, patch.object(run, 'parse_args', return_value=(cfg, SimpleNamespace(no_agent=True))), \
             patch.object(run, '_main', return_value=0) as play:
            self.assertEqual(run.main(run.claim_agent_label), 0)   # 不带智能体的运行不用容器
        hold.assert_not_called()
        play.assert_called_once()
        with busy as hold, patch.object(sys, 'argv', ['preparation', '--agent', 'shared', '--knowledge', 'full']), \
             patch.object(preparation, 'prepare') as prepare, self.assertRaisesRegex(SystemExit, '正在被另一个主控使用'):
            preparation.main()
        hold.assert_called_once_with('shared', False)
        prepare.assert_not_called()
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'run_state.json').write_text(
                json.dumps({'agent': 'shared', 'knowledge_profile': 'explore'}), encoding='utf-8')
            with busy as hold, patch.object(sys, 'argv', ['chat', '--run', directory]), \
                 patch.object(chat, 'chat') as talk, self.assertRaisesRegex(SystemExit, '正在被另一个主控使用'):
                chat.main()
        hold.assert_called_once_with('shared', True)
        talk.assert_not_called()

    def test_the_play_entry_point_claims_its_label(self):
        tree = ast.parse(Path(run.__file__).read_text(encoding='utf-8'))
        block = next(node for node in tree.body if isinstance(node, ast.If) and '__name__' in ast.unparse(node.test))
        self.assertIn('main(claim_agent_label)', ast.unparse(block))

    @unittest.skipUnless(os.name == 'nt', '命名互斥锁只在 Windows 上有')
    def test_two_real_processes_cannot_hold_one_label(self):
        label = f'label-test-{os.getpid()}'
        holder = subprocess.Popen(
            [sys.executable, '-X', 'utf8', '-c', 'import sys; from orchestrator.game_process import hold_agent_label as hold; '
             'hold(sys.argv[1], True); print("held", flush=True); sys.stdin.read()', label],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), 'held')
            self.assertTrue(game_process.agent_label_busy(label, True))
            self.assertFalse(game_process.agent_label_busy(label, False))
            with self.assertRaisesRegex(RuntimeError, label):
                game_process.hold_agent_label(label, True, attempts=2, delay=.05)
        finally:
            holder.communicate(timeout=30)
        game_process.hold_agent_label(label, True)                 # 那个进程退出后就能用了
        self.assertFalse(game_process.agent_label_busy(label, True))


class LaunchRejectionTests(unittest.TestCase):
    """Only a definitive Windows refusal is reported as 'no process was created'."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / 'local/background').mkdir(parents=True)
        patcher = patch.object(background, 'ROOT', self.root)
        patcher.start(); self.addCleanup(patcher.stop)

    def launch(self, **run):
        fake_os = SimpleNamespace(name='nt', environ=os.environ)
        directory = self.root / 'local/background/attempt'
        with patch.object(background, 'os', fake_os), \
             patch.object(background.subprocess, 'CREATE_NO_WINDOW', 0, create=True), \
             patch.object(background.subprocess, 'run', **run):
            try:
                return background.launch(['--agent', 'a'], directory=directory)
            finally:
                self.assertTrue(directory.is_dir())   # restart must handle an existing directory

    def test_transient_status_read_conflict_waits_for_the_host_instead_of_failing(self):
        """Windows can refuse a read while the host replaces status.json; the launcher keeps waiting."""
        from orchestrator import session_store
        directory = self.root / 'local/background/attempt'
        def started(*args, **kwargs):
            (directory / 'status.json').write_text('{"state": "running", "host_pid": 7}', encoding='utf-8')
            return SimpleNamespace(stdout='{"ReturnValue":0,"ProcessId":7}')
        real, calls = session_store.load_json, []
        def flaky(path, **kwargs):
            calls.append(path)
            if len(calls) == 1:
                raise PermissionError(13, 'The process cannot access the file because it is being used by another process')
            return real(path, **kwargs)
        with patch.object(session_store, 'load_json', side_effect=flaky):
            folder, data = self.launch(side_effect=started)
        self.assertEqual((folder, data['state']), (directory, 'running'))
        self.assertEqual(len(calls), 2)

    def test_wmi_failure_code_is_a_definitive_rejection(self):
        with self.assertRaises(background.LaunchRejected):
            self.launch(return_value=SimpleNamespace(stdout='{"ReturnValue":9,"ProcessId":null}'))

    def test_powershell_error_is_a_definitive_rejection(self):
        failure = subprocess.CalledProcessError(1, 'powershell.exe', output='', stderr='Invoke-CimMethod failed')
        with self.assertRaisesRegex(background.LaunchRejected, 'Invoke-CimMethod'):
            self.launch(side_effect=failure)

    def test_powershell_error_in_console_code_page_keeps_its_text(self):
        """Windows PowerShell 5.1 writes redirected errors in the console code page (GBK on Chinese systems).
        Decoding them as UTF-8 failed inside the reader thread and the dialog showed only the exit status."""
        stderr = ('Invoke-CimMethod : 拒绝访问 \r\n    + FullyQualifiedErrorId : HRESULT 0x80041003,'
                  'Microsoft.Management.Infrastructure.CimCmdlets.InvokeCimMethodCommand').encode('gbk')
        def run(command, **kwargs):
            err = stderr
            if kwargs.get('encoding'):        # like subprocess's reader thread: a failed decode loses the stream
                try:
                    err = stderr.decode(kwargs['encoding'], kwargs.get('errors', 'strict'))
                except UnicodeDecodeError:
                    err = None
            raise subprocess.CalledProcessError(1, command, output=b'' if not kwargs.get('encoding') else '',
                                                stderr=err)
        with patch.object(background, '_oem_encoding', return_value='cp936', create=True), \
             self.assertRaises(background.LaunchRejected) as caught:
            self.launch(side_effect=run)
        message = str(caught.exception)
        self.assertIn('拒绝访问', message)
        self.assertIn('0x80041003', message)
        self.assertIn('Low Mandatory Level', message)          # access denied comes with the integrity-level hint
        self.assertIn('clear_integrity_label.ps1', message)
        script = Path(__file__).resolve().parent.parent / 'tools' / 'clear_integrity_label.ps1'
        self.assertTrue(script.is_file())
        self.assertTrue(script.read_bytes().startswith(b'\xef\xbb\xbf'))   # Windows PowerShell 5.1 reads Chinese only with a BOM

    def test_other_powershell_errors_get_no_access_denied_hint(self):
        failure = subprocess.CalledProcessError(1, 'powershell.exe', output=b'', stderr='Invoke-CimMethod : 无效类'.encode('gbk'))
        with patch.object(background, '_oem_encoding', return_value='cp936', create=True), \
             self.assertRaises(background.LaunchRejected) as caught:
            self.launch(side_effect=failure)
        self.assertIn('无效类', str(caught.exception))
        self.assertNotIn('Mandatory', str(caught.exception))

    def test_byte_output_from_powershell_is_parsed(self):
        directory = self.root / 'local/background/attempt'
        def started(*args, **kwargs):
            (directory / 'status.json').write_text('{"state": "running", "host_pid": 7}', encoding='utf-8')
            return SimpleNamespace(stdout=b'{"ReturnValue":0,"ProcessId":7}\r\n')
        folder, data = self.launch(side_effect=started)
        self.assertEqual((folder, data['host_pid']), (directory, 7))

    def test_timeout_is_not_reported_as_rejected(self):
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            self.launch(side_effect=subprocess.TimeoutExpired('powershell.exe', 30))
        self.assertNotIsInstance(caught.exception, background.LaunchRejected)

    def test_slow_machine_is_waited_for_instead_of_reported_as_a_failed_launch(self):
        """A cold or busy machine can take tens of seconds to start PowerShell and then the host; both
        waits are 'stuck' detectors, far above the old 30 s and 10 s. The clock here is the test's own."""
        directory = self.root / 'local/background/attempt'
        clock = SimpleNamespace(now=1000.0)
        def sleep(seconds):
            clock.now += seconds
            if clock.now >= 1045 and not (directory / 'status.json').exists():     # host reports in after 45 s
                (directory / 'status.json').write_text('{"state": "running", "host_pid": 7}', encoding='utf-8')
        fake_time = SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep, strftime=time.strftime, time=time.time)
        run = MagicMock(return_value=SimpleNamespace(stdout='{"ReturnValue":0,"ProcessId":7}'))
        with patch.object(background, 'time', fake_time):
            folder, data = self.launch(new=run)
        self.assertEqual((folder, data['state']), (directory, 'running'))
        self.assertEqual(run.call_args.kwargs['timeout'], background.POWERSHELL_WAIT_S)
        self.assertGreaterEqual(background.POWERSHELL_WAIT_S, 90)

    def test_host_that_never_reports_is_still_given_up_on(self):
        clock = SimpleNamespace(now=0.0)
        fake_time = SimpleNamespace(monotonic=lambda: clock.now, strftime=time.strftime, time=time.time,
                                    sleep=lambda seconds: setattr(clock, 'now', clock.now + seconds))
        with patch.object(background, 'time', fake_time), self.assertRaisesRegex(RuntimeError, '宿主未确认就绪'):
            self.launch(return_value=SimpleNamespace(stdout='{"ReturnValue":0,"ProcessId":7}'))
        self.assertGreaterEqual(clock.now, background.HOST_READY_WAIT_S)


if __name__ == '__main__':
    unittest.main()
