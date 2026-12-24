"""控制台切换两条控制线时，页面上的东西各是各的：启动失败的提示、开跑表单里的地图目录与存档列表、迟到的回复。
真实页面在浏览器里跑，只把 HTTP 接口换成假的；两条线的回复内容不同，混了就能看出来。"""
import asyncio
from pathlib import Path
import time
import unittest
from urllib.parse import parse_qs, urlparse

from orchestrator.launch_options import DEFAULTS

FIRST, SECOND = 47774, 47784
SAVES = {FIRST: [{'name': 'mine', 'slot': 0}, {'name': 'test', 'slot': 7}], SECOND: [{'name': 'copy', 'slot': 3}]}
ROWS = [{'number': 1, 'label': '第一条线', 'bridge_port': FIRST, 'mcp_port': 47780, 'running': False},
        {'number': 2, 'label': '第二条线', 'bridge_port': SECOND, 'mcp_port': 47781, 'running': False}]


class ConsoleLinesPageTests(unittest.TestCase):
    def run_page(self, check):
        asyncio.run(self.open(check))

    async def open(self, check):
        try:
            from playwright.async_api import async_playwright, expect
        except ImportError:
            self.skipTest('Playwright is needed to check the console')
        self.expect, self.catalogs, self.hold, self.held = expect, [], None, None
        self.busy = getattr(self, 'busy', False)

        async def handle(route):
            url = urlparse(route.request.url)
            if url.netloc != 'console.test':
                return await route.abort()
            line = int(parse_qs(url.query).get('line', [FIRST])[0])
            if url.path == '/console':
                return await route.fulfill(content_type='text/html; charset=utf-8',
                    body=(Path(__file__).resolve().parents[1] / 'overlay/console.html').read_text(encoding='utf-8'))
            if url.path == '/api/console/options':
                return await route.fulfill(json={
                    'runtimes': [{'id': 'claude:anthropic', 'engine': 'claude', 'provider': 'anthropic', 'label': 'A'}],
                    'defaults': DEFAULTS, 'saves': SAVES[line], 'chapters': [{'id': 0, 'label': '序章'}], 'sides': [], 'checkpoints': {},
                    'tunables': [], 'tunable_groups': [], 'maps': [{'id': 'celeste', 'label': '蔚蓝', 'enabled': True}],
                    'machine': {}, 'last': {}, 'profiles': {'stored': True, 'selected': 'mine', 'profiles': [{'id': 'mine', 'name': '我的'}],
                        'current': {'id': 'mine', 'name': '我的', 'readonly': False, 'form': {'pins': [], 'mode': 'explore'}}}})
            if url.path == '/api/console/status':
                if self.busy:
                    await asyncio.sleep(.3)      # 比运行记录晚到
                    return await route.fulfill(json={'game': {}, 'obs': {}, 'orchestrator': {'running': True}, 'run': {'dir': f'runs/{line}', 'state': {}},
                                                     'lines': [{**row, 'running': True, 'run': f'runs/{row["bridge_port"]}'} for row in ROWS]})
                broken = {'failed': True, 'launched_wall': self.started, 'host_exit_code': 2, 'log_tail': '第一条线的报错'}
                return await route.fulfill(json={'game': {}, 'obs': {}, 'lines': ROWS,
                                                 'orchestrator': {'running': False, **(broken if line == FIRST else {})}})
            if url.path == '/api/console/campaign-catalog':
                self.catalogs.append(route.request.post_data_json)
                return await route.fulfill(json={'maps': [{'sid': f'maps/{self.catalogs[-1]["bridge_port"]}', 'mode': 0, 'name': '图'}]})
            if url.path == '/api/control':
                if self.hold is not None and line == FIRST:
                    self.held.set()
                    await self.hold.wait()
                return await route.fulfill(json={'run': f'runs/{line}', 'control': {}})
            if url.path == '/api/console/runs':
                return await route.fulfill(json=[{'dir': f'runs/{port}', 'agent': name, 'stamp': f'20261224-0004{number}0', 'bridge_port': port, 'line': number,
                                                  'finished': port is None, 'recording_pending': port == FIRST, 'game_released': None}
                                                 for number, port, name in ((2, SECOND, 'b'), (1, FIRST, 'a'), (3, None, '以前的'))])
            if url.path == '/api/models':
                return await route.fulfill(json={'models': [{'id': 'opus', 'efforts': ['high'], 'default_effort': 'high'}]})
            return await route.fulfill(json={'/api/console/kb': {'documents': [], 'deny': [], 'allow': []}, '/api/console/runs': [],
                                             '/api/console/preview': {'command': '预览'}, '/hud/history': {'items': []},
                                             '/api/console/last': {'last': {}}}.get(url.path, {}))

        self.started = time.time()
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as error:
                self.skipTest(f'Chromium unavailable: {error}')
            try:
                page = await browser.new_page()
                errors = []
                page.on('pageerror', lambda e: errors.append(str(e)))
                await page.route('**/*', handle)
                await page.goto('http://console.test/console#run', wait_until='domcontentloaded')
                await expect(page.locator('#lineBar button')).to_have_count(2)
                await expect(page.locator('#save option')).to_have_count(3)
                await check(page)
                self.assertEqual(errors, [])
            finally:
                await browser.close()

    @staticmethod
    async def switch(page, number):
        await page.locator('#lineBar button').nth(number - 1).click()

    def test_a_failed_start_is_shown_only_on_its_own_line(self):
        async def check(page):
            banner = page.locator('#launchBanner')
            await self.expect(banner).to_be_visible()
            await self.switch(page, 2)
            await self.expect(banner).to_be_hidden()
            await self.switch(page, 1)
            await self.expect(banner).to_be_visible()
            await page.click('#launchDismiss')
            await self.switch(page, 2)
            await self.switch(page, 1)
            await self.expect(page.locator('#lineBar button').first).to_have_attribute('aria-pressed', 'true')
            await self.expect(banner).to_be_hidden()
        self.run_page(check)

    def test_the_start_form_reads_maps_and_saves_from_the_selected_line(self):
        async def check(page):
            await page.eval_on_selector('#save', 'e => { e.value = "slot:0"; }')
            await page.evaluate('loadMapTaskCatalog()')
            await self.switch(page, 2)
            await self.expect(page.locator('#mapTaskMap option')).to_have_count(0)    # 上一条线的目录不留着
            await self.expect(page.locator('#save option').first).to_have_text('copy（槽位 3）')
            await page.evaluate('loadMapTaskCatalog()')
            self.assertEqual(self.catalogs, [{'bridge_port': FIRST, 'mcp_port': 47780}, {'bridge_port': SECOND, 'mcp_port': 47781}])
            await self.switch(page, 1)
            await self.expect(page.locator('#save option').first).to_have_text('mine（槽位 0）')
            await self.expect(page.locator('#save')).to_have_value('slot:0')          # 还是这条线原来选的那个
            await page.evaluate('document.getElementById("refreshSaves").click()')
            await page.wait_for_function('!document.getElementById("refreshSaves").disabled')
            await self.expect(page.locator('#save')).to_have_value('slot:0')
        self.run_page(check)

    def test_runs_on_both_lines_are_listed_as_running(self):
        self.busy = True
        async def check(page):
            rows = page.locator('#runs li')
            for number in (1, 2):
                await self.switch(page, number)
                await page.evaluate('refreshRuns()')
                await self.expect(rows).to_have_count(3)
                await self.expect(rows.nth(0)).to_contain_text('进行中')
                await self.expect(rows.nth(1)).to_contain_text('进行中')
                self.assertEqual(await page.locator('#runs li .tag').all_text_contents(), ['无录像', '正在录像', '无录像'])
        self.run_page(check)

    def test_a_half_written_message_stays_on_its_line(self):
        async def check(page):
            await page.evaluate('document.getElementById("message").value = "给第一条线的话"')
            await self.switch(page, 2)
            await self.expect(page.locator('#message')).to_have_value('')
            await page.evaluate('document.getElementById("message").value = "给第二条线的话"')
            await self.switch(page, 1)
            await self.expect(page.locator('#message')).to_have_value('给第一条线的话')
        self.run_page(check)

    def test_a_late_reply_for_the_other_line_is_dropped(self):
        async def check(page):
            await page.wait_for_function('ui.controlRun === "runs/47774"')
            # 记下每次写进页面状态的“当前运行”和当时选中的线
            await page.evaluate('''() => { let value = ui.controlRun; window.seen = [];
                Object.defineProperty(ui, "controlRun", { get: () => value, set: v => { value = v; seen.push([ui.line, v]); } }); }''')
            self.hold, self.held = asyncio.Event(), asyncio.Event()
            await self.held.wait()              # 第一条线的一次查询已经发出，还没有回复
            await self.switch(page, 2)
            self.hold.set()
            await page.wait_for_function('seen.some(([line, run]) => line === 47784 && run)')
            seen = await page.evaluate('seen')
            self.assertEqual({run for line, run in seen if line == SECOND and run}, {'runs/47784'}, seen)
        self.run_page(check)


if __name__ == '__main__':
    unittest.main()
