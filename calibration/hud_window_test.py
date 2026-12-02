"""Independent HUD window lifecycle; no game-dependent hide or forced pinning."""
import queue
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from overlay.window import main, manage, retain_tray_on_close
from overlay.placement import PlacementAPI
from overlay.layout import Layout


class WindowTests(unittest.TestCase):
    def test_startup_allows_text_selection_without_enabling_body_drag(self):
        webview = MagicMock()
        before_load = webview.create_window.return_value.events.before_load
        layout = MagicMock()
        layout.topmost = True
        with patch.dict('sys.modules', {'webview': webview}), \
             patch('sys.argv', ['overlay.window', '--url', 'http://hud.test/hud']), \
             patch('overlay.window.sys.platform', 'win32'), \
             patch('overlay.window.HudInstance') as instance, \
             patch('overlay.window.find_hud_window', return_value=None), \
             patch('overlay.window.set_dpi_awareness'), \
             patch('overlay.window.Layout', return_value=layout), \
             patch('urllib.request.urlopen') as ready:
            self.assertEqual(main(), 0)
        ready.assert_called_once_with('http://hud.test/hud', timeout=2)
        options = webview.create_window.call_args.kwargs
        self.assertTrue(options['text_select'])
        self.assertFalse(options['easy_drag'])
        self.assertIs(options['js_api']._window, webview.create_window.return_value)
        before_load.__iadd__.assert_called_once()
        webview.start.assert_called_once()

    def run_window(self, commands=(), minimized=False, visible_again=False, layout=None, on_sleep=None, control=None):
        user=MagicMock();user.IsWindow.side_effect=[True,True,False];user.IsIconic.return_value=minimized
        user.IsWindowVisible.side_effect=[False,visible_again]
        window=MagicMock();placement=PlacementAPI();placement._window=window
        for command in commands:placement._commands.put(command)
        args=SimpleNamespace(placement=placement,interval=.25,control=control)
        rect=(500,100,420,760)
        if layout is None:
            layout=MagicMock();layout.topmost=True;layout.window_target.return_value=rect
        with patch('overlay.window._user32',return_value=user),patch('overlay.window.initialize_style',return_value=1), \
             patch('overlay.window.per_pixel_alpha'),patch('overlay.window.Layout',return_value=layout), \
             patch('overlay.window.TrayControl') as tray,patch('overlay.window.client_rect',return_value=rect), \
             patch('overlay.window.window_work_area',return_value=(0,0,1920,1080)), \
             patch('overlay.window.time.sleep', side_effect=lambda _: on_sleep(placement) if on_sleep else None):
            manage(window,args)
        return user,window,placement,layout,tray

    def test_locked_layout_does_not_stop_commands_or_later_quit(self):
        with tempfile.TemporaryDirectory() as folder:
            layout = Layout(Path(folder) / 'layout.json')
            layout.save_window((500, 100, 420, 760), True)
            before = layout.path.read_bytes()
            # Keep the real manager, layout mutations, serializer and command queue.
            # Only the final filesystem replace fails, as in the live traceback.
            with patch('pathlib.Path.replace', side_effect=PermissionError('locked layout')), \
                 self.assertLogs('overlay.layout', level='WARNING') as logs:
                _, window, placement, _, _ = self.run_window(
                    ['pin', 'close', 'restore', 'reset'], layout=layout,
                    on_sleep=lambda p: p._commands.put('quit'))
            self.assertGreaterEqual(len(logs.output), 6)
            window.hide.assert_called_once()
            window.show.assert_called_once()
            window.restore.assert_called_once()
            window.destroy.assert_called_once()
            self.assertTrue(placement._quitting)
            self.assertEqual(layout.path.read_bytes(), before)
            self.assertEqual(list(Path(folder).iterdir()), [layout.path])
            # A later write can recover; failed writes never claim the file changed.
            layout.save_window((600, 200, 420, 760), False)
            self.assertEqual(Layout(layout.path).window_target((0, 0, 1920, 1080)), (600, 200, 420, 760))

    def test_window_never_auto_hides_or_repositions_after_initial_restore(self):
        user,window,_,_,_=self.run_window()
        user.ShowWindow.assert_not_called()
        self.assertEqual(user.SetWindowPos.call_count,1)
        self.assertTrue(user.SetWindowPos.call_args.args[-1]&4) # preserve z-order
        window.minimize.assert_not_called()
        window.restore.assert_not_called()

    def test_user_controls_pin_hide_restore_and_quit(self):
        user,window,placement,layout,tray=self.run_window(['pin','close','restore','quit'])
        self.assertFalse(window.on_top)
        self.assertFalse(placement._topmost)
        tray.return_value.set_topmost.assert_called_once_with(False)
        window.minimize.assert_not_called()
        window.hide.assert_called_once()
        window.show.assert_called_once()
        window.restore.assert_called_once()
        window.destroy.assert_called_once()
        self.assertTrue(placement._quitting)
        user.ShowWindow.assert_not_called()

    def test_minimized_geometry_does_not_overwrite_saved_normal_bounds(self):
        _,_,_,layout,_=self.run_window(minimized=True)
        self.assertEqual(layout.save_window.call_count,1)

    def test_hidden_window_does_not_resave_geometry_on_close(self):
        _,window,_,layout,_=self.run_window(['close','close'])
        self.assertEqual(window.hide.call_count,2)
        window.minimize.assert_not_called()
        self.assertEqual(layout.save_window.call_count,2) # initial restore and explicit hide
        window.destroy.assert_not_called()

    def test_close_keeps_window_alive_and_tray_can_restore(self):
        _,window,_,_,_=self.run_window(['close','restore'])
        window.hide.assert_called_once()
        window.show.assert_called_once()
        window.destroy.assert_not_called()

    def test_repeated_hide_commands_do_not_trust_cached_visibility(self):
        _,window,_,_,_=self.run_window(['close','close'])
        self.assertEqual(window.hide.call_count,2)
        window.show.assert_not_called()

    def test_page_reload_cannot_restore_a_hidden_window(self):
        _,window,_,_,_=self.run_window(['close'],visible_again=True)
        self.assertEqual(window.hide.call_count,2)
        window.show.assert_not_called()
        window.destroy.assert_not_called()

    def test_launcher_wake_restores_through_the_existing_command_queue(self):
        user = MagicMock()
        user.IsWindow.side_effect = [True, True, True, False]
        user.IsIconic.return_value = False
        user.IsWindowVisible.return_value = False
        window = MagicMock()
        placement = PlacementAPI()
        placement._commands.put('close')
        instance = MagicMock()
        instance.wake_requested.side_effect = [False, True, False]
        args = SimpleNamespace(placement=placement, interval=.25, instance=instance)
        with patch('overlay.window._user32', return_value=user), \
             patch('overlay.window.initialize_style', return_value=1), \
             patch('overlay.window.per_pixel_alpha'), patch('overlay.window.Layout'), \
             patch('overlay.window.TrayControl'), patch('overlay.window.client_rect', return_value=(0, 0, 420, 760)), \
             patch('overlay.window.window_work_area', return_value=(0, 0, 1920, 1080)), \
             patch('overlay.window.time.sleep'):
            manage(window, args)
        window.hide.assert_called_once()
        window.show.assert_called_once()
        window.restore.assert_called_once()

    def test_native_close_is_cancelled_until_explicit_quit(self):
        window=MagicMock();placement=PlacementAPI()
        event=window.events.closing
        retain_tray_on_close(window,placement)
        callback=event.__iadd__.call_args.args[0]
        self.assertFalse(callback())
        self.assertEqual(placement._commands.get_nowait(),'close')
        placement._quitting=True
        self.assertTrue(callback())
        self.assertTrue(placement._commands.empty())

    def test_page_bridge_only_accepts_window_commands_when_enabled(self):
        placement=PlacementAPI()
        self.assertFalse(placement.window_action('close'))
        placement._enabled=True
        self.assertFalse(placement.window_action('unknown'))
        self.assertTrue(placement.window_action('minimize'))
        self.assertEqual(placement._commands.get_nowait(),'close')

    def test_private_window_uses_the_same_tray_and_can_quit_without_submitting_a_game_command(self):
        control = MagicMock()
        _, window, placement, _, tray = self.run_window(['quit'], control=control)
        tray.assert_called_once_with(window, placement)
        window.destroy.assert_called_once()
        control.submit.assert_not_called()

    def test_default_launcher_prefers_private_hud_owner(self):
        with patch('sys.argv', ['overlay.window']), patch('overlay.window.sys.platform', 'win32'), \
             patch('overlay.window.request_existing_hud', return_value=True) as wake, \
             patch('overlay.window.HudInstance') as public, patch('overlay.window.open_window') as open_window:
            self.assertEqual(main(), 0)
        from overlay.hud_startup import PRIVATE_HUD_LAUNCH
        wake.assert_called_once_with(PRIVATE_HUD_LAUNCH)
        public.assert_not_called()
        open_window.assert_not_called()


class PrivateWindowTests(unittest.IsolatedAsyncioTestCase):
    async def test_unacknowledged_wake_survives_delayed_exit_and_reopens_with_original_private_binding(self):
        from asyncio import CancelledError, create_task
        from orchestrator.run import PrivateHudWindow
        from overlay.hud_startup import PRIVATE_HUD_WINDOW
        launcher = MagicMock()
        first, replacement = MagicMock(), MagicMock()
        first.poll.side_effect = [None, None, 0]
        replacement.poll.return_value = None
        for process in (first, replacement):
            process.control_ready.is_set.return_value = True
            process.control_restored.is_set.return_value = False
        launcher.wake_requested.side_effect = [True, False, CancelledError()]
        run_dir = Path('fixture-run')
        window = PrivateHudWindow(12345, run_dir, launcher)
        window.process = first
        with patch('orchestrator.run.asyncio.sleep', new_callable=AsyncMock), \
             patch('overlay.hud_startup.request_existing_hud', return_value=True) as restore, \
             patch('orchestrator.run.start_hud_window', return_value=replacement) as start, \
             patch('orchestrator.run.stop_hud_window') as stop:
            with self.assertRaises(CancelledError):
                await create_task(window.watch())
            self.assertIs(window.process, replacement)
            await window.close()
        restore.assert_called_once_with(PRIVATE_HUD_WINDOW)
        start.assert_called_once_with(12345, run_dir, private=True)
        self.assertEqual([call.args[0] for call in stop.call_args_list], [first, replacement])

    async def test_acknowledged_wake_does_not_reopen_a_window_later_exited_from_the_tray(self):
        from asyncio import CancelledError
        from orchestrator.run import PrivateHudWindow
        from threading import Event
        launcher = MagicMock()
        launcher.wake_requested.side_effect = [True, False, CancelledError()]
        process = MagicMock()
        process.poll.side_effect = [None, 0]
        process.control_restored = Event()
        window = PrivateHudWindow(12345, Path('fixture-run'), launcher)
        window.process = process
        with patch('orchestrator.run.asyncio.sleep', new_callable=AsyncMock), \
             patch('overlay.hud_startup.request_existing_hud', return_value=True), \
             patch('orchestrator.run.start_hud_window') as start, \
             patch('orchestrator.run.stop_hud_window', side_effect=lambda child: child.control_restored.set()) as stop:
            with self.assertRaises(CancelledError):
                await window.watch()
        start.assert_not_called()
        stop.assert_called_once_with(process)

    async def test_later_wake_retries_a_failed_window_signal_without_closing_the_window(self):
        from asyncio import CancelledError
        from orchestrator.run import PrivateHudWindow
        launcher = MagicMock()
        launcher.wake_requested.side_effect = [True, True, CancelledError()]
        process = MagicMock()
        process.poll.return_value = None
        process.control_restored.is_set.side_effect = [False, False, True]
        window = PrivateHudWindow(12345, Path('fixture-run'), launcher)
        window.process = process
        with patch('orchestrator.run.asyncio.sleep', new_callable=AsyncMock), \
             patch('overlay.hud_startup.request_existing_hud', side_effect=[OSError('signal'), True]) as restore, \
             patch('orchestrator.run.start_hud_window') as start, patch('orchestrator.run.stop_hud_window') as stop:
            with self.assertRaises(CancelledError):
                await window.watch()
        self.assertEqual(restore.call_count, 2)
        start.assert_not_called()
        stop.assert_not_called()

    async def test_second_wake_remains_pending_if_first_restore_ack_arrives_during_exit(self):
        from asyncio import CancelledError
        from orchestrator.run import PrivateHudWindow
        from threading import Event
        launcher = MagicMock()
        launcher.wake_requested.side_effect = [True, True, False, CancelledError()]
        first, replacement = MagicMock(), MagicMock()
        first.poll.side_effect = [None, None, 0]
        first.control_restored = Event()
        replacement.poll.return_value = None
        replacement.control_ready.is_set.return_value = True
        replacement.control_restored.is_set.return_value = False
        window = PrivateHudWindow(12345, Path('fixture-run'), launcher)
        window.process = first
        with patch('orchestrator.run.asyncio.sleep', new_callable=AsyncMock), \
             patch('overlay.hud_startup.request_existing_hud', return_value=True) as restore, \
             patch('orchestrator.run.start_hud_window', return_value=replacement) as start, \
             patch('orchestrator.run.stop_hud_window', side_effect=lambda child: child.control_restored.set()):
            with self.assertRaises(CancelledError):
                await window.watch()
        restore.assert_called_once()
        start.assert_called_once_with(12345, Path('fixture-run'), private=True)

    async def test_shutdown_cancels_an_unready_replacement_without_leaving_a_waiting_thread(self):
        import asyncio
        from orchestrator.run import PrivateHudWindow
        launcher = MagicMock()
        process = MagicMock()
        process.poll.return_value = None
        process.control_ready.is_set.return_value = False
        window = PrivateHudWindow(12345, Path('fixture-run'), launcher)
        with patch('orchestrator.run.start_hud_window', return_value=process), \
             patch('orchestrator.run.stop_hud_window') as stop:
            waiting = asyncio.create_task(window.open())
            await asyncio.sleep(0)
            self.assertIs(window.process, process)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
            await window.close()
        stop.assert_called_once_with(process)

    async def test_exited_window_cleanup_does_not_block_the_loop_and_is_joined_on_cancel(self):
        import asyncio
        from orchestrator.run import PrivateHudWindow
        from threading import Event
        entered, released, completed = Event(), Event(), Event()
        process = MagicMock()
        window = PrivateHudWindow(12345, Path('fixture-run'), MagicMock())
        window.process = process

        def stop(child):
            self.assertIs(child, process)
            entered.set()
            if released.wait(timeout=2):
                completed.set()

        with patch('orchestrator.run.stop_hud_window', side_effect=stop):
            cleanup = asyncio.create_task(window.close())
            try:
                async with asyncio.timeout(1):
                    while not entered.is_set():
                        await asyncio.sleep(.01)
                self.assertFalse(cleanup.done())
                cleanup.cancel()
                await asyncio.sleep(0)
                self.assertFalse(cleanup.done())
                cleanup.cancel()
                await asyncio.sleep(0)
                self.assertFalse(cleanup.done())
            finally:
                released.set()
            with self.assertRaises(asyncio.CancelledError):
                await cleanup
        self.assertTrue(completed.is_set())


if __name__=='__main__':unittest.main()
