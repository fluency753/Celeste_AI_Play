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
            if url.path == '/map_task_controls.js':
                return await route.fulfill(content_type='text/javascript; charset=utf-8',
                    body=(Path(__file__).resolve().parents[1] / 'overlay/map_task_controls.js').read_text(encoding='utf-8'))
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

    def test_banner_resumes_the_displayed_run_when_both_are_frozen(self):
        async def check(page):
            async def status(route):
                line = int(parse_qs(urlparse(route.request.url).query).get('line', [FIRST])[0])
                await route.fulfill(json={'game': {'running': True, 'active': True}, 'obs': {}, 'lines': ROWS,
                    'orchestrator': {'running': False}, 'release_target': {'run': f'runs/{line}', 'bridge_port': line}})
            async def runs(route):
                await route.fulfill(json=[{'dir': f'runs/{port}', 'agent': name, 'stamp': f'20261224-0004{number}0',
                    'bridge_port': port, 'line': number, 'resumable': True, 'finished': True}
                    for number, port, name in ((2, SECOND, 'b'), (1, FIRST, 'a'))])
            await page.route('**/api/console/runs', runs)
            await page.route('**/api/console/status*', status)
            await page.evaluate('async () => { await refreshRuns(); await refreshStatus(); }')
            for number, port, name in ((1, FIRST, 'a'), (2, SECOND, 'b')):
                await self.switch(page, number)
                await self.expect(page.locator('#frozenText')).to_contain_text(f' {name} ')
                async with page.expect_request('**/api/console/resume') as sent:
                    await page.click('#resumeLatest')
                self.assertEqual((await sent.value).post_data_json['run'], f'runs/{port}')
        self.run_page(check)

    def test_receipt_survives_poll_while_sending_and_switch_away(self):
        async def check(page):
            status = await page.evaluate("""async () => {
                let accept;
                const c = createMapTaskControls({submit: () => new Promise(resolve => accept = resolve),
                    changed: () => {}, report: toast});
                const map = {sid:"Collab/Map",mode:0};
                const task = {goal:{map, kind:"clear"}, total:1, index:0, started:true,
                    requests:[{name:"外图",id:"request",map,reason:"解锁"}]};
                const snapshot = {connected:true,chapter_plan:{map_task:task}};
                c.update("first", snapshot, true);
                document.querySelector("#mapTaskRequests button").click();
                c.update("first", snapshot, true);
                c.update("second", {}, false);
                accept({id:41});
                await Promise.resolve();
                c.update("first", snapshot, true);
                const id = c.pendingId();
                c.update("first", {connected:false,map_action_receipt:{id:41,status:"error",detail:"运行已停止"}}, false);
                return [id, c.pendingId(), document.getElementById("toast").textContent];
            }""")
            self.assertEqual(status, [41, None, '运行已停止'])
        self.run_page(check)

    def test_remote_game_directory_change_invalidates_the_selected_save(self):
        async def check(page):
            await self.switch(page, 2)
            await self.expect(page.locator('#save')).to_have_value('slot:3')
            await page.evaluate('loadMapTaskCatalog()')
            await page.route('**/api/console/options?line=47784',
                             lambda r: r.fulfill(json={'saves': [{'name': 'other', 'slot': 4}], 'save_game_dir': 'new'}))
            await page.route('**/api/console/status?line=47784', lambda r: r.fulfill(json={
                'lines': [ROWS[0], {**ROWS[1], 'game_dir': 'new'}], 'game': {}, 'obs': {}, 'orchestrator': {}}))
            await page.evaluate('refreshStatus()')
            await self.expect(page.locator('#save')).to_have_value('slot:4')
            await self.expect(page.locator('#mapTaskMap option')).to_have_count(0)
            await self.expect(page.locator('#start')).to_be_enabled()
            async with page.expect_request('**/api/console/start') as sent:
                await page.click('#start')
            self.assertEqual((await sent.value).post_data_json['save_game_dir'], 'new')
        self.run_page(check)

    def test_reassigning_active_copy_reloads_catalog_saves_and_preview(self):
        async def check(page):
            await self.switch(page, 2)
            await self.expect(page.locator('#save')).to_have_value('slot:3')
            await page.evaluate('loadMapTaskCatalog()')
            await page.eval_on_selector('#secondLineDir', 'e => e.value = "new"')
            await page.route('**/api/console/lines/assign', lambda r: r.fulfill(json={'dir': 'new', 'lines': ROWS}))
            await page.route('**/api/console/options?line=47784',
                             lambda r: r.fulfill(json={'saves': [{'name': 'other', 'slot': 4}]}))
            async with page.expect_request('**/api/console/preview') as sent:
                await page.evaluate('assignLine(2)')
                await self.expect(page.locator('#save')).to_have_value('slot:4')
            self.assertEqual((await sent.value).post_data_json['line'], SECOND)
            await self.expect(page.locator('#mapTaskMap option')).to_have_count(0)
        self.run_page(check)

    def test_stop_needs_a_fresh_confirmation_on_the_new_line(self):
        async def check(page):
            await page.evaluate('confirmTwice("stopRun", "确认第一条线")')
            await self.switch(page, 2)
            self.assertFalse(await page.evaluate('confirmTwice("stopRun", "确认第二条线")'))
        self.run_page(check)

    def test_switch_back_cannot_accept_options_from_an_earlier_visit(self):
        async def check(page):
            blocked, release, ready = asyncio.Event(), asyncio.Event(), asyncio.Event()
            async def old_saves(route):
                blocked.set()
                await release.wait()
                await route.fulfill(json={'saves': [{'name': 'old', 'slot': 8}]})
            async def stale_status(route):
                await ready.wait()
                await route.fallback()
            await page.route('**/api/console/options?line=47784', old_saves, times=1)
            await page.evaluate('() => { window.firstSwitch = selectLine(47784); }')
            try:
                await asyncio.wait_for(blocked.wait(), 10)
                await page.route('**/api/console/status*', stale_status)
                await page.evaluate('() => { selectLine(47774); window.secondSwitch = selectLine(47784); }')
                release.set()
                await page.evaluate('window.firstSwitch')
                await self.expect(page.locator('#save option')).to_have_count(0)
                await self.expect(page.locator('#start')).to_be_disabled()
            finally:
                release.set()
                ready.set()
            await page.evaluate('window.secondSwitch')
            await self.expect(page.locator('#save')).to_have_value('slot:3')
            await self.expect(page.locator('#start')).to_be_enabled()
        self.run_page(check)

    def test_switch_invalidates_previous_save_until_a_successful_refresh(self):
        async def check(page):
            blocked, release = asyncio.Event(), asyncio.Event()
            async def hold(route):
                blocked.set()
                await release.wait()
                await route.fulfill(status=503, json={'error': 'fixture'})
            await page.route('**/api/console/options?line=47784', hold, times=1)
            await self.expect(page.locator('#start')).to_be_enabled()
            await self.switch(page, 2)
            try:
                await asyncio.wait_for(blocked.wait(), 10)
                await self.expect(page.locator('#start')).to_be_disabled()
                await self.expect(page.locator('#save option')).to_have_count(0)
            finally:
                release.set()
            await self.expect(page.locator('#saveNote')).to_contain_text('失败')
            await self.expect(page.locator('#command')).to_have_text('')
            await self.expect(page.locator('#sumSave')).to_contain_text('失败')
            await self.expect(page.locator('#start')).to_be_disabled()
            await page.click('[data-page="saves"]')
            await page.click('#refreshSaves')
            await page.click('[data-page="run"]')
            await self.expect(page.locator('#start')).to_be_enabled()
            async with page.expect_request('**/api/console/start') as sent:
                await page.click('#start')
            data = (await sent.value).post_data_json
            self.assertEqual((data['line'], data['options']['save']['slot']), (SECOND, 3))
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
