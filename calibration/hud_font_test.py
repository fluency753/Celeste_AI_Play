import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from overlay.typography import load_font, change_font


class FontTests(unittest.TestCase):
    def test_budget_uses_control_font_and_wraps_without_clipping(self):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            self.skipTest('Playwright is needed to run the HUD page')
        html = (Path(__file__).resolve().parents[1] / 'overlay/hud.html').read_text(encoding='utf-8')
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except Error as error:
                self.skipTest(f'Chromium unavailable: {error}')
            try:
                for width, dpi, scale in ((420, 1.5, 1), (562, 1.5, 1.25), (200, 1, 1.25), (420, 1, 1.8),
                                          (200, 1, 1.8), (200, 1.5, 1.8)):
                    with self.subTest(width=width, dpi=dpi, scale=scale):
                        page = browser.new_page(viewport={'width': round(width / dpi), 'height': 900},
                                                device_scale_factor=dpi)
                        detail = '本次设置已生效，剩余预算为 30 分钟。' * 3
                        page.route('**/*', lambda route: route.abort())
                        page.route('**/hud', lambda route: route.fulfill(content_type='text/html; charset=utf-8', body=html))
                        page.route('**/hud/state', lambda route: route.fulfill(json={
                            'now': time.time(), 'config': {'font_scale': scale}, 'metrics': {'status': 'thinking'}}))
                        page.route('**/api/control', lambda route: route.fulfill(json={'run': 'fixture', 'control': {
                            'connected': True, 'wall_budget_control': True,
                            'actions': [{'kind': 'wall_budget', 'status': 'submitted', 'detail': detail}]}}))
                        page.goto('http://hud.test/hud')
                        page.evaluate("document.documentElement.classList.add('hud-desktop')")
                        page.locator('#wallBudgetStatus').wait_for(timeout=5000)
                        page.wait_for_function("""s => Math.abs(parseFloat(document.body.style.getPropertyValue('--px')) - s) < .001""",
                                               arg=scale / dpi, timeout=5000)
                        row = page.locator('#wallBudgetControls')
                        sizes = page.locator('#agentSend, #wallBudgetControls label, #wallBudgetMinutes, #wallBudgetApply').evaluate_all(
                            'els => els.map(e => getComputedStyle(e).fontSize)')
                        self.assertEqual(sizes, [sizes[0]] * 4)
                        self.assertTrue(row.evaluate('e => e.scrollWidth <= e.clientWidth + 1'))
                        minutes = page.locator('#wallBudgetMinutes')
                        minutes.fill('30')
                        field = minutes.bounding_box()
                        self.assertGreaterEqual(field['width'], 4 * float(sizes[0].removesuffix('px')))
                        button = page.locator('#wallBudgetApply').bounding_box()
                        center = button['y'] + button['height'] / 2
                        if width >= 420:
                            self.assertAlmostEqual(field['y'] + field['height'] / 2, center, delta=1)
                        else:
                            self.assertGreaterEqual(button['y'], field['y'] + field['height'])
                        self.assertLessEqual(button['height'], page.locator('#agentSend').bounding_box()['height'] + 1)
                        self.assertGreaterEqual(page.locator('#wallBudgetStatus').bounding_box()['y'], button['y'] + button['height'])
                        if width >= 420 and scale <= 1.25:
                            label = row.locator('label').bounding_box()
                            self.assertAlmostEqual(label['y'] + label['height'] / 2, center, delta=1)
                        page.close()
            finally:
                browser.close()

    def test_font_scale_persists_and_is_bounded(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "font.json"
            self.assertEqual(load_font(path), 1)
            self.assertEqual(change_font(1, path), 1.05)
            self.assertEqual(load_font(path), 1.05)
            for _ in range(30):
                change_font(1, path)
            self.assertEqual(load_font(path), 1.8)
            for _ in range(40):
                change_font(-1, path)
            self.assertEqual(load_font(path), .6)


if __name__ == "__main__":
    unittest.main()
