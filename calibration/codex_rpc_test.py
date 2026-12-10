"""RPC transport failures preserve diagnostics without starting a model or game."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from orchestrator.codex_container import CodexLoginRequired
from orchestrator.codex_rpc import CodexRPC, CodexRPCError, LOGIN_REFRESH_TIMEOUT


class CodexRPCReadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)

    def rpc_with_stream(self, data, *, limit=128, container=None):
        rpc = CodexRPC(self.directory, container=container)
        stream = asyncio.StreamReader(limit=limit)
        stream.feed_data(data)
        stream.feed_eof()
        rpc.proc = SimpleNamespace(stdout=stream)
        rpc.pending[1] = asyncio.get_running_loop().create_future()
        return rpc

    async def test_oversized_actual_readline_propagates_original_type_and_message_to_request(self):
        rpc = self.rpc_with_stream(b'x' * 100 + b'\n', limit=16)
        with self.assertRaises(ValueError):
            await rpc._read()
        with self.assertRaisesRegex(ConnectionError, 'ValueError:.*[Ll]imit'):
            await rpc.pending[1]

    async def test_malformed_protocol_json_identifies_parse_failure(self):
        rpc = self.rpc_with_stream(b'{broken json}\n')
        with self.assertRaises(ValueError):
            await rpc._read()
        with self.assertRaisesRegex(ConnectionError, 'JSONDecodeError'):
            await rpc.pending[1]

    async def test_clean_eof_reports_disconnect_to_every_unresolved_request(self):
        rpc = self.rpc_with_stream(b'')
        rpc.pending[2] = asyncio.get_running_loop().create_future()
        rpc.pending[3] = asyncio.get_running_loop().create_future()
        rpc.pending[3].set_result('already completed')
        await rpc._read()
        for ident in (1, 2):
            with self.subTest(ident=ident), self.assertRaises(ConnectionError):
                await rpc.pending[ident]
        self.assertEqual(await rpc.pending[3], 'already completed')

    async def test_unexpected_eof_records_exit_code_this_servers_stderr_and_container_state(self):
        import json
        from unittest.mock import patch
        log = self.directory / 'codex_stderr.log'
        log.write_text('上一个 App Server 的旧输出\n', encoding='utf-8')
        rpc = self.rpc_with_stream(b'', container='celeste-agent-x')
        rpc._stderr_start = log.stat().st_size
        with log.open('a', encoding='utf-8') as stream:
            stream.write('ERROR codex_core: stream disconnected before completion\n')
        async def wait():
            return 137
        rpc.proc.wait = wait
        with patch('orchestrator.codex_container.container_state', return_value='exited 退出码=137 OOM=false'):
            await rpc._read()
        with self.assertRaises(ConnectionError) as caught:
            await rpc.pending[1]
        message = str(caught.exception)
        for part in ('进程退出码 137', '容器 exited', 'app_server_exits.jsonl'):
            self.assertIn(part, message)
        record = json.loads((self.directory / 'app_server_exits.jsonl').read_text(encoding='utf-8'))
        self.assertEqual(record['exit_code'], 137)
        self.assertIn('stream disconnected', record['stderr_tail'])
        self.assertNotIn('旧输出', record['stderr_tail'])

    async def test_own_close_is_not_recorded_as_a_disconnect(self):
        rpc = self.rpc_with_stream(b'')
        rpc.closing = True
        await rpc._read()
        with self.assertRaises(ConnectionError):
            await rpc.pending[1]
        self.assertFalse((self.directory / 'app_server_exits.jsonl').exists())
        self.assertIsNone(rpc.disconnect)

    async def test_valid_response_remains_successful_when_stream_ends(self):
        rpc = self.rpc_with_stream(b'{"id":1,"result":{"thread":{"id":"original"}}}\n')
        await rpc._read()
        self.assertEqual(await rpc.pending[1], {'thread': {'id': 'original'}})

    async def test_explicit_refusal_retains_structured_error_for_retry_classification(self):
        import json
        from orchestrator.codex_recovery import is_model_unavailable
        error = {'code': -32000, 'message': 'Selected model is at capacity',
                 'data': {'httpStatusCode': 503}}
        rpc = self.rpc_with_stream((json.dumps({'id': 1, 'error': error}) + '\n').encode())
        await rpc._read()
        with self.assertRaises(CodexRPCError) as caught:
            await rpc.pending[1]
        self.assertEqual(caught.exception.error, error)
        self.assertTrue(is_model_unavailable(caught.exception))

    async def test_failed_startup_refresh_surfaces_timeout_or_login_required(self):
        rpc = CodexRPC(self.directory, container='fixture')
        for args, expected in (
                ({'return_value': {'account': None, 'requiresOpenaiAuth': True}}, CodexLoginRequired),
                ({'side_effect': CodexRPCError({'message': '401 Unauthorized'})}, CodexLoginRequired),
                ({'side_effect': CodexRPCError({'message': 'Your access token could not be refreshed because '
                    'your refresh token has expired. Please log out and sign in again.'})}, CodexLoginRequired),
                ({'side_effect': CodexRPCError({'message': 'Your access token could not be refreshed because '
                    'your refresh token was revoked. Please log out and sign in again.'})}, CodexLoginRequired),
                ({'side_effect': CodexRPCError({'message': 'Your access token could not be refreshed. '
                    'Please log out and sign in again.'})}, CodexLoginRequired),
                ({'side_effect': TimeoutError()}, RuntimeError),
                ({'return_value': {}}, RuntimeError)):
            with self.subTest(args=args), self.assertRaises(expected) as caught:
                rpc.request = AsyncMock(**args)
                await rpc._refresh_login_token()
            rpc.request.assert_awaited_once_with('account/read', {'refreshToken': True}, timeout=LOGIN_REFRESH_TIMEOUT)
            if expected is CodexLoginRequired:
                self.assertEqual(caught.exception.container, 'fixture')
            else:
                self.assertIn('刷新登录令牌', str(caught.exception))

    async def test_startup_refresh_preserves_rpc_refusal(self):
        rpc = CodexRPC(self.directory)
        error = {'code': -32601, 'message': 'Unsupported method'}
        rpc.request = AsyncMock(side_effect=CodexRPCError(error))
        with self.assertRaisesRegex(CodexRPCError, '刷新登录令牌.*Unsupported method') as caught:
            await rpc._refresh_login_token()
        self.assertEqual(caught.exception.error, error)


if __name__ == '__main__':
    unittest.main()
