import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from orchestrator.model_catalog import normalize_models, load_models, resolve_selection, fetch_models, read_models


def model(ident, **extra):
    return {'model':ident,'displayName':ident.upper(),'inputModalities':['text','image'],
            'supportedReasoningEfforts':[{'reasoningEffort':'low'},{'reasoningEffort':'high'}],
            'defaultReasoningEffort':'high',**extra}


class ModelTests(unittest.TestCase):
    def test_catalog_keeps_model_declared_efforts_and_filters_invalid_entries(self):
        result=normalize_models([model('one',isDefault=True),model('hidden',hidden=True),
            model('text-only',inputModalities=['text']),model('future-model',supportedReasoningEfforts=[
                {'reasoningEffort':'ultra'}, {'reasoningEffort':'minimal'}, {'reasoningEffort':'future'},
                {'reasoningEffort':'ultra'}, {'reasoningEffort':None}, {'reasoningEffort':'bad\nvalue'}]),
            model('one'),None])
        self.assertEqual([item['id'] for item in result['models']],['one', 'future-model'])
        self.assertEqual(result['default_model'],'one')
        self.assertEqual(result['models'][0]['efforts'],['low','high'])
        self.assertEqual(result['models'][1]['efforts'],['ultra','minimal','future'])

    def test_empty_catalog_is_an_error_instead_of_guessed_model_names(self):
        with self.assertRaises(RuntimeError):normalize_models([])

    def test_single_agent_catalog_deduplicates_known_ultra_aliases_and_defaults(self):
        declared = [{'reasoningEffort': name} for name in ('low', 'xhigh', 'max', 'ultra')]
        result = normalize_models([
            model(ident, defaultReasoningEffort='ultra', supportedReasoningEfforts=declared)
            for ident in ('gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-5.6-sol')
        ])
        for row, effective in zip(result['models'], ('xhigh', 'xhigh', 'max')):
            self.assertEqual(row['efforts'], ['low', 'xhigh', 'max'])
            self.assertEqual(row['default_effort'], effective)
            self.assertEqual(row['effort_aliases'], {'ultra': effective})
            with patch('orchestrator.model_catalog.load_models', return_value=result):
                self.assertEqual(resolve_selection(row['id'], 'ultra'), (row['id'], effective))
                self.assertEqual(resolve_selection(row['id'], 'max'), (row['id'], 'max'))

    def test_multi_agent_catalog_keeps_ultra_when_enabled(self):
        declared = [{'reasoningEffort': name} for name in ('xhigh', 'max', 'ultra')]
        with patch('orchestrator.model_catalog.CODEX_MULTI_AGENT_ENABLED', True):
            result = normalize_models([model('gpt-6.2-astra', defaultReasoningEffort='ultra',
                                             supportedReasoningEfforts=declared)])
        row = result['models'][0]
        self.assertEqual(row['efforts'], ['xhigh', 'max', 'ultra'])
        self.assertEqual(row['default_effort'], 'ultra')
        self.assertNotIn('effort_aliases', row)

    def test_selection_and_effort_must_both_exist_in_catalog(self):
        with patch('orchestrator.model_catalog.load_models',return_value=normalize_models([model('one')])):
            self.assertEqual(resolve_selection('','high'),('one','high'))
            with self.assertRaises(ValueError):resolve_selection('typo','high')
            with self.assertRaises(ValueError):resolve_selection('one','max')

    def test_concurrent_reads_reuse_cache_and_refresh_is_explicit(self):
        fixture=normalize_models([model('one')])
        with patch('orchestrator.model_catalog._cached',None),patch('orchestrator.model_catalog._loaded',0), \
             patch('orchestrator.model_catalog.fetch_models',AsyncMock(return_value=fixture)) as fetch:
            with ThreadPoolExecutor(max_workers=6) as pool:
                results=list(pool.map(lambda _:load_models(),range(6)))
            self.assertEqual(fetch.call_count,1)
            results[0]['models'].clear()
            self.assertEqual(len(load_models()['models']),1)
            load_models(refresh=True)
            self.assertEqual(fetch.call_count,2)


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_falsy_cursor_is_not_a_completed_catalog(self):
        for cursor in (False, 0, [], {}):
            with self.subTest(cursor=cursor):
                rpc = SimpleNamespace(request=AsyncMock(return_value={'data': [model('one')], 'nextCursor': cursor}))
                with self.assertRaisesRegex(RuntimeError, '分页游标无效'):
                    await read_models(rpc, include_hidden=True)

    async def test_read_only_discovery_pages_and_closes_without_creating_threads(self):
        rpc=SimpleNamespace(start=AsyncMock(),close=AsyncMock(),request=AsyncMock(side_effect=[
            {'data':[model('one')],'nextCursor':'page2'},{'data':[model('two')],'nextCursor':None}]))
        with patch('orchestrator.container.ensure_container',return_value='account-fixture'), \
             patch('orchestrator.model_catalog.CodexRPC',return_value=rpc) as factory:
            result=await fetch_models()
        self.assertEqual(factory.call_args.kwargs['container'], 'account-fixture')
        self.assertFalse(factory.call_args.kwargs['require_login'])
        self.assertEqual([m['id'] for m in result['models']],['one','two'])
        self.assertEqual([call.args[0] for call in rpc.request.call_args_list],['model/list','model/list'])
        self.assertEqual(rpc.request.call_args_list[1].args[1]['cursor'],'page2')
        rpc.close.assert_awaited_once()

    async def test_discovery_failure_still_closes_app_server(self):
        rpc=SimpleNamespace(start=AsyncMock(),close=AsyncMock(),request=AsyncMock(side_effect=RuntimeError('offline')))
        with patch('orchestrator.container.ensure_container',return_value='account-fixture'), \
             patch('orchestrator.model_catalog.CodexRPC',return_value=rpc),self.assertRaises(RuntimeError):
            await fetch_models()
        rpc.close.assert_awaited_once()


if __name__=='__main__':unittest.main()
