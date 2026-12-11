import curses
from concurrent.futures import Future
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from devtui.config import Config, UserError
from devtui.mouse import KEY_ALT_C
from devtui.process import Job
from devtui.logview import HISTORY_LIMIT, LogView
from devtui.text import clean, slice_cells, text_width
from devtui.tui import UI


class LogViewTests(unittest.TestCase):
    def view(self):
        view = LogView("Logs / api", ("server", "api"), [f"line {i}" for i in range(100)])
        view.set_viewport(10, 40)
        return view

    def test_reading_freezes_output_until_live_tail_is_resumed(self):
        view = self.view()
        self.assertEqual(view.top, 90)
        view.key(curses.KEY_PPAGE)
        self.assertFalse(view.follow)
        self.assertEqual(view.top, 81)
        view.update(["new output"])
        self.assertEqual(view.lines[-1], "line 99")
        self.assertEqual(view.top, 81)
        self.assertEqual(view.key(ord("G")), "refresh")
        view.update(["new output"])
        self.assertEqual(view.lines, ["new output"])
        self.assertEqual(view.top, 0)

    def test_literal_case_insensitive_search_wraps_between_matching_lines(self):
        view = self.view()
        view.lines[10] = "ERROR [db] . failure"
        view.lines[80] = "error [db] . again"
        view.key(ord("/"))
        for char in "error [db] .":
            view.key(ord(char))
        view.key(10)
        self.assertEqual(view.matches, [10, 80])
        self.assertEqual(view.match_index, 0)  # wraps from the tail
        self.assertTrue(view.top <= 10 < view.top + view.height)
        view.key(ord("n"))
        self.assertEqual(view.match_index, 1)
        view.key(ord("N"))
        self.assertEqual(view.match_index, 0)
        view.key(ord("N"))
        self.assertEqual(view.match_index, 1)

    def test_search_reveals_match_beyond_right_edge_and_supports_unicode(self):
        view = LogView("Output", ("job", None), ["a" * 200 + "接続エラー"])
        view.set_viewport(10, 30)
        view.key(ord("/"))
        for char in "接続エラー":
            view.key(-2, char)
        view.key(10)
        self.assertEqual(view.matches, [0])
        self.assertGreater(view.column, 150)
        self.assertIn("接続エラー", slice_cells(view.lines[0], view.column, view.width))

    def test_escape_clears_search_before_closing_view_and_q_can_be_searched(self):
        view = self.view()
        view.key(ord("/"))
        view.key(ord("q"))
        self.assertEqual(view.query, "q")
        self.assertIsNone(view.key(27))
        self.assertFalse(view.editing)
        self.assertEqual(view.query, "")
        self.assertEqual(view.key(27), "close")

    def test_home_end_resize_empty_logs_and_no_matches(self):
        view = self.view()
        view.key(curses.KEY_HOME)
        self.assertEqual(view.top, 0)
        view.set_viewport(200, 40)
        view.key(curses.KEY_NPAGE)
        self.assertEqual(view.top, 0)
        view.key(ord("/"))
        view.key(ord("!"))
        view.key(10)
        self.assertEqual(view.message, "No matches")
        view.key(curses.KEY_END)
        view.update([])
        self.assertEqual(view.top, 0)

    def test_wide_characters_survive_horizontal_clipping(self):
        self.assertEqual(slice_cells("ab日本cd", 2, 4), "日本")
        clipped = slice_cells("ab日本cd", 3, 3)
        self.assertEqual(text_width(clipped), 3)
        self.assertEqual(clipped, " 本")

    def test_log_sanitization_preserves_printable_text_and_strips_controls(self):
        original = "接続 e\u0301 ➜ api"
        self.assertEqual(clean(original), original)
        self.assertEqual(clean("\x1b[31m" + original + "\x1b[0m\t\x07\u200b"), original)
        self.assertEqual(slice_cells("\x1b[31m日本\x1b[0m", 1, 3), " 本")

    def test_identical_snapshot_preserves_search_position_but_loads_initial_data(self):
        line = "\x1b[31merror\x1b[0m"
        view = LogView("Logs", ("server", "api"), [line], loaded=False)
        self.assertIsNone(view.key(ord("C")))
        self.assertEqual(view.message, "Logs are still loading")
        self.assertTrue(view.update(iter([line])))
        self.assertTrue(view.loaded)
        self.assertEqual(view.message, "")
        self.assertEqual(view.lines, ["error"])
        view.query = "error"
        view.find_matches()
        view.match_index = 0
        self.assertFalse(view.update([line]))
        self.assertEqual(view.match_index, 0)
        self.assertTrue(view.update([line, "error again"]))
        self.assertEqual(view.matches, [0, 1])
        self.assertEqual(view.match_index, -1)

    def test_highlights_are_clipped_to_visible_cells_and_keep_combining_marks(self):
        view = LogView("Logs", ("server", "api"), ["abcd日本 e\u0301 " + "x" * 100 + " e\u0301"])
        view.column = 5  # The first visible column clips the wide 日 character.
        win = Mock()
        win.getmaxyx.return_value = (12, 40)
        color = lambda value: value
        match_style = color(7) | curses.A_BOLD
        view.query = "日本"
        view.draw(win, color)
        self.assertEqual([call.args for call in win.addstr.call_args_list if call.args[3] == match_style],
                         [(2, 8, " 本", match_style)])
        win.reset_mock()
        view.query = "e"
        view.draw(win, color)
        self.assertEqual([call.args for call in win.addstr.call_args_list if call.args[3] == match_style],
                         [(2, 12, "e\u0301", match_style)])

    def test_failed_initial_load_reports_error_and_cannot_be_copied(self):
        view = LogView("Logs", ("server", "api"), loaded=False)
        view.load_error = "permission denied"
        self.assertIsNone(view.key(ord("C")))
        win = Mock()
        win.getmaxyx.return_value = (12, 80)
        view.draw(win, lambda value: value)
        text = "\n".join(call.args[2] for call in win.addstr.call_args_list)
        self.assertIn("FAILED", text)
        self.assertIn("Log read failed: permission denied", text)
        self.assertNotIn("Loading up to", text)

    def test_read_error_keeps_snapshot_and_copy_feedback_visible(self):
        view = LogView("Logs", ("server", "api"), ["previous log"])
        view.load_error = "permission denied"
        self.assertEqual(view.key(ord("C")), "copy_all")
        view.message = "Copied 1 line"
        win = Mock()
        win.getmaxyx.return_value = (12, 80)
        view.draw(win, lambda value: value)
        text = "\n".join(call.args[2] for call in win.addstr.call_args_list)
        self.assertIn("FOLLOW", text)
        self.assertIn("previous log", text)
        self.assertIn("Copied 1 line  |  Log read failed: permission denied", text)


class FullScreenTests(unittest.TestCase):
    def ui(self):
        ui = UI(Mock(config=Config(Path.cwd() / "mise.toml", (), ("api", "web"))))
        self.addCleanup(ui.pool.shutdown)
        ui.servers = [{"name": "api", "status": "running"}, {"name": "web", "status": "running"}]
        ui.logs = {"api": ["recent"]}
        ui.next_poll = float("inf")
        return ui

    def test_start_failure_opens_captured_output_for_the_selected_server(self):
        ui = self.ui()
        job = Job("server:start:api", ["mise", "daemons", "start", "api"], Path.cwd(), {})
        ui.backend.daemon_command.return_value = job.argv
        with patch.object(ui.jobs, "start", return_value=job):
            ui.action(ord("s"))
        ui.backend.daemon_command.assert_called_once_with("start", "api")
        ui.action(ord("F"))
        self.assertIsNone(ui.log_view)
        job.append("API failed to bind port")
        job.code = 7
        job.done.set()
        ui.poll()
        ui.action(ord("j"))
        ui.action(ord("F"))
        self.assertIsNone(ui.log_view)
        self.assertIn("web", ui.message)
        ui.action(ord("k"))
        ui.action(ord("F"))
        self.assertEqual(ui.log_view.lines, ["API failed to bind port"])
        self.assertIn("Startup failure / exit 7", ui.log_view.title)
        ui.backend.logs.assert_not_called()
        ui.action(27)
        self.assertIsNone(ui.log_view)
        self.assertEqual(ui.selected()[0], "api")

    def test_latest_failure_survives_successful_start_and_excludes_stop_and_cancel(self):
        ui = self.ui()

        def finish(key, action, code, output, cancelled=False):
            job = Job(f"server:{action}:api", [], Path.cwd(), {}, code=code, cancelled=cancelled)
            job.append(output)
            job.done.set()
            with patch.object(ui.jobs, "start", return_value=job):
                ui.action(ord(key))
            ui.poll()

        finish("s", "start", 4, "first failure")
        finish("r", "restart", 9, "latest failure")
        finish("s", "start", 0, "successful start")
        finish("x", "stop", 5, "stop failure")
        finish("r", "restart", -15, "cancelled restart", cancelled=True)
        ui.action(ord("F"))
        self.assertEqual(ui.log_view.lines, ["latest failure"])
        self.assertEqual(ui.log_view.title, "Startup failure / exit 9 / server:restart:api")

    def test_copy_visible_rows_includes_full_width_without_screen_chrome(self):
        ui = self.ui()
        ui.log_view = LogView("Logs / api", ("server", "api"), ["above", "日本語" + "x" * 120, "last visible", "below"])
        ui.log_view.set_viewport(2, 20)
        ui.log_view.follow, ui.log_view.top, ui.log_view.column = False, 1, 60
        with patch("devtui.tui.copy_text") as copy:
            ui.action(ord("c"))
            copy.assert_called_once_with("日本語" + "x" * 120 + "\nlast visible\n")
        self.assertEqual(ui.log_view.message, "Copied 2 lines (visible rows)")
        self.assertEqual((ui.log_view.top, ui.log_view.column, ui.log_view.follow), (1, 60, False))

    def test_all_copy_shortcuts_include_hidden_rows_and_keep_search_conditions(self):
        ui = self.ui()
        ui.log_view = LogView("Output", ("job", None), ["above", "middle", "below"])
        ui.log_view.set_viewport(1, 20)
        ui.log_view.follow, ui.log_view.top = False, 1
        ui.log_view.query = "middle"
        for key in (KEY_ALT_C, ord("ç"), ord("C")):
            with self.subTest(key=key), patch("devtui.tui.copy_text") as copy:
                ui.action(key)
                copy.assert_called_once_with("above\nmiddle\nbelow\n")
            self.assertEqual(ui.log_view.message, "Copied 3 lines (all loaded)")
        self.assertEqual(ui.log_view.query, "middle")

    def test_copy_failure_is_shown_inside_view_and_does_not_clear_logs(self):
        ui = self.ui()
        ui.log_view = LogView("Logs", ("server", "api"), ["keep"])
        with patch("devtui.tui.copy_text", side_effect=UserError("clipboard unavailable")):
            ui.action(ord("c"))
        self.assertEqual(ui.log_view.message, "Copy failed: clipboard unavailable")
        self.assertEqual(ui.log_view.lines, ["keep"])

    def test_copy_does_not_overwrite_clipboard_for_loading_empty_or_search_input(self):
        ui = self.ui()
        with patch("devtui.tui.copy_text") as copy:
            ui.log_view = LogView("Logs", ("server", "api"), ["partial"], loaded=False)
            ui.action(ord("c"))
            self.assertEqual(ui.log_view.message, "Logs are still loading")
            ui.log_view = LogView("Logs", ("server", "api"), [])
            ui.action(ord("C"))
            self.assertEqual(ui.log_view.message, "No logs to copy")
            ui.log_view = LogView("Logs", ("server", "api"), ["log"])
            ui.action(ord("/"))
            ui.action(ord("c"))
            ui.action(ord("ç"), "ç")
            ui.action(KEY_ALT_C)
            self.assertEqual(ui.log_view.query, "cç")
            copy.assert_not_called()

    def test_full_screen_loads_older_history_and_does_not_move_server_selection(self):
        ui = self.ui()
        fetched = Future()
        ui.action(ord("f"))
        self.assertFalse(ui.log_view.loaded)
        with patch.object(ui.pool, "submit", return_value=fetched) as submit:
            ui.poll()
            self.assertEqual(submit.call_args.args[-1], HISTORY_LIMIT)
            fetched.set_result({"log": ("api", "\n".join(f"line {i}" for i in range(400))), "log_limit": HISTORY_LIMIT, "errors": []})
            ui.poll()
        self.assertEqual(len(ui.log_view.lines), 400)
        ui.action(ord("k"))
        ui.follow_selected_server()
        self.assertIsNone(ui.log_target)  # paused history stops new log fetches
        self.assertEqual(ui.index[0], 0)
        ui.action(ord("s"))
        ui.backend.daemon_command.assert_not_called()
        ui.action(27)
        self.assertIsNone(ui.log_view)
        self.assertEqual(ui.selected()[0], "api")

    def test_run_output_full_screen_freezes_and_resumes_while_job_runs(self):
        ui = self.ui()
        job = Mock(label="test", status="running")
        job.output.return_value = ["before"]
        ui.jobs.items = [job]
        ui.tab = 3
        ui.action(10)
        self.assertEqual(ui.log_view.lines, ["before"])
        ui.action(ord(" "))
        job.output.return_value = ["before", "after"]
        ui.log_view.update(job.output())
        self.assertEqual(ui.log_view.lines, ["before"])
        ui.action(ord("G"))
        ui.log_view.update(job.output())
        self.assertEqual(ui.log_view.lines[-1], "after")
        ui.action(ord("q"))
        self.assertIsNone(ui.log_view)


if __name__ == "__main__":
    unittest.main()
