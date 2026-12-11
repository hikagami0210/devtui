from concurrent.futures import Future
import curses
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from devtui.config import Config, HISTORY_LIMIT, UserError
from devtui.process import Job
from devtui.tui import UI


class RefreshTests(unittest.TestCase):
    def setUp(self):
        config = Config(Path("/workspace/mise.toml"), (), ("api", "web"))
        self.ui = UI(Mock(config=config))
        self.addCleanup(self.ui.pool.shutdown)
        self.ui.servers = [{"name": "api"}, {"name": "web"}]
        self.ui.backend.servers.side_effect = lambda: self.ui.servers
        self.ui.log_target = "api"
        self.ui.next_poll = float("inf")

    def test_refresh_preserves_target_when_server_order_changes(self):
        ui = self.ui
        ui.query = "running"
        original = [{"name": name, "status": "running"} for name in ("api", "web")]
        ui.servers = original
        ui.apply_snapshot({"servers": list(reversed(original))})
        self.assertEqual(ui.selected()[0], "api")
        ui.follow_selected_server()
        self.assertEqual(ui.log_target, "api")
        with patch.object(ui, "start"):
            ui.action(ord("x"))
        ui.backend.daemon_command.assert_called_once_with("stop", "api")
        ui.apply_snapshot({"servers": [{"name": "web", "status": "running"}]})
        self.assertEqual(ui.selected()[0], "web")

    def test_failed_preview_read_leaves_previous_logs_and_recovers(self):
        ui = self.ui
        ui.logs["api"] = ["old log"]
        ui.backend.logs.side_effect = [UserError("fixture read failure"), "new log"]
        ui.apply_snapshot(ui.snapshot(False, "api"))
        self.assertEqual(ui.logs["api"], ["old log"])
        self.assertEqual(ui.log_errors, {"api": "fixture read failure"})

        screen = Mock()
        screen.getmaxyx.return_value = (24, 100)
        ui.draw(screen)
        rendered = [call.args[2] for call in screen.addstr.call_args_list]
        self.assertTrue(any("Log read failed: fixture read failure" in line for line in rendered))
        self.assertIn("old log", rendered)

        ui.apply_snapshot(ui.snapshot(False, "api"))
        self.assertEqual(ui.logs["api"], ["new log"])
        self.assertEqual(ui.log_errors, {})

    def test_cold_read_failure_then_identical_cache_still_loads_full_view(self):
        ui = self.ui
        ui.logs["api"] = ["cached"]
        ui.action(ord("f"))
        view = ui.log_view
        ui.apply_snapshot({"log_error": ("api", "offline"), "log_limit": HISTORY_LIMIT})
        self.assertEqual(view.lines, ["cached"])
        self.assertFalse(view.loaded)
        self.assertEqual(view.load_error, "offline")
        with patch("devtui.tui.copy_text") as copy:
            ui.action(ord("C"))
        copy.assert_not_called()

        result = {"log": ("api", "cached"), "log_limit": HISTORY_LIMIT}
        self.assertTrue(ui.apply_snapshot(result))
        self.assertTrue(view.loaded)
        self.assertEqual(view.load_error, "")
        self.assertFalse(ui.apply_snapshot(result))

    def test_late_error_does_not_replace_frozen_view_and_resume_repaints(self):
        ui = self.ui
        ui.action(ord("f"))
        ui.apply_snapshot({"log": ("api", "old"), "log_limit": HISTORY_LIMIT})
        view = ui.log_view
        ui.action(ord(" "))
        ui.apply_snapshot({"log_error": ("api", "offline"), "log_limit": HISTORY_LIMIT})
        self.assertEqual(view.load_error, "")
        recovered = {"log": ("api", "new"), "log_limit": HISTORY_LIMIT}
        ui.apply_snapshot(recovered)
        self.assertEqual(view.lines, ["old"])
        self.assertEqual(ui.logs["api"], ["new"])
        ui.action(ord("G"))
        self.assertTrue(ui.apply_snapshot(recovered))
        self.assertEqual(view.lines, ["new"])

    def test_pending_clear_discards_in_flight_log_error(self):
        ui = self.ui
        ui.clear_future = ("api", Future())
        ui.apply_snapshot({"log_error": ("api", "discarded"), "log_limit": HISTORY_LIMIT})
        self.assertEqual(ui.log_errors, {})

    def test_idle_skips_redraw_but_jobs_resize_and_input_still_draw(self):
        ui = self.ui
        ui.tab = 3
        ui.log_target = None
        job = Job("Mise tasks:test", [], ui.backend.config.root, {})
        ui.jobs.items = [job]
        screen = Mock()
        screen.getmaxyx.return_value = (24, 80)
        draw_counts = []
        ui.draw = Mock(wraps=ui.draw)
        ui.next_poll = float("inf")

        def change_result():
            ui.future = Future()
            ui.future.set_result({"servers": [{"name": "api", "status": "running"}]})

        def resize():
            screen.getmaxyx.return_value = (25, 80)

        def finish():
            job.code = 0
            job.done.set()

        steps = iter([
            (None, -1),
            (change_result, -1),
            (lambda: job.append("live"), -1),
            (resize, -1),
            (None, "f"),
            (lambda: job.append("full screen"), -1),
            (None, " "),
            (lambda: job.append("paused"), -1),
            (finish, -1),
            (None, "\x1b"),
            (None, "q"),
        ])

        def read(_window):
            draw_counts.append(ui.draw.call_count)
            change, key = next(steps)
            if change:
                change()
            if key == -1:
                raise curses.error()
            return key, None

        with patch.object(ui.pool, "submit", return_value=Future()), \
                patch("devtui.tui.MouseInput") as mouse, patch("curses.curs_set"), \
                patch("curses.has_colors", return_value=False), patch("curses.set_escdelay", create=True):
            mouse.return_value.get_input.side_effect = read
            ui.loop(screen)
        self.assertEqual(draw_counts, [1, 1, 2, 3, 4, 5, 6, 7, 7, 8, 9])
        self.assertIsNone(ui.log_view)
        self.assertEqual(job.output(), ["live", "full screen", "paused"])
