from bisect import bisect_left, bisect_right
import curses
import re

from .text import clean, fit, slice_cells, slice_clean_cells, text_width
from .config import HISTORY_LIMIT
from .mouse import KEY_ALT_C
from .i18n import translate


def _visible_matches(line, pattern, column, width):
    right_edge = column + width
    ascii_line = line.isascii()
    previous_end = end_cell = 0
    for match in pattern.finditer(line):
        start, end = match.span()
        if ascii_line:
            start_cell, end_cell = start, end
        else:
            start_cell = end_cell + text_width(line[previous_end:start])
            end_cell = start_cell + text_width(match[0])
            previous_end = end
        if start_cell >= right_edge:
            break
        left = max(start_cell, column)
        right = min(end_cell, right_edge)
        if left < right:
            yield left - column, right - left


class LogView:
    """A frozen snapshot while browsing, or a live tail while following."""

    def __init__(self, title, source, lines=(), loaded=True, language="en"):
        self.title = title
        self.language = language
        self.source = source
        self._snapshot = tuple(lines)
        self.lines = [clean(line) for line in self._snapshot]
        self.loaded = loaded
        self.load_error = ""
        self.follow = True
        self.top = 0
        self.column = 0
        self.height = 20
        self.width = 80
        self.query = ""
        self.editing = False
        self.matches = []
        self.match_index = -1
        self.message = ""
        self.set_viewport(self.height, self.width)

    def t(self, template, **values):
        return translate(self.language, template, **values)

    @property
    def max_top(self):
        return max(0, len(self.lines) - self.height)

    def set_viewport(self, height, width):
        self.height, self.width = max(1, height), max(1, width)
        self.top = self.max_top if self.follow else min(self.top, self.max_top)

    def update(self, lines):
        """Apply a snapshot when following, and report whether the view changed."""
        if self.loaded and not self.follow:
            return False
        snapshot = tuple(lines)
        if self.loaded and self._snapshot == snapshot:
            return False
        self._snapshot = snapshot
        self.lines = [clean(line) for line in snapshot]
        if not self.loaded:
            self.message = ""
        self.loaded = True
        self.set_viewport(self.height, self.width)
        self.find_matches()
        return True

    def pattern(self):
        return re.compile(re.escape(self.query), re.IGNORECASE) if self.query else None

    def find_matches(self):
        pattern = self.pattern()
        self.matches = [i for i, line in enumerate(self.lines) if pattern.search(line)] if pattern else []
        self.match_index = -1

    def scroll(self, amount):
        self.follow = False
        self.top = max(0, min(self.max_top, self.top + amount))

    def pan(self, amount):
        self.follow = False
        longest = max((text_width(line) for line in self.lines[self.top:self.top + self.height]), default=0)
        self.column = max(0, min(max(0, longest - self.width), self.column + amount))

    def wheel(self, dx, dy):
        if not self.loaded:
            return
        if dy:
            self.scroll(dy)
        if dx:
            self.pan(dx)

    def jump(self, direction=1):
        self.follow = False
        if not self.matches:
            self.message = self.t("No matches" if self.query else "Press / to search")
            return
        if self.match_index >= 0:
            index = self.match_index + direction
        elif direction > 0:
            index = bisect_left(self.matches, self.top)
        else:
            index = bisect_right(self.matches, self.top) - 1
        self.match_index = index % len(self.matches)
        line = self.matches[self.match_index]
        self.top = max(0, min(self.max_top, line - self.height // 2))
        match = self.pattern().search(self.lines[line])
        left = text_width(self.lines[line][:match.start()])
        right = text_width(self.lines[line][:match.end()])
        if left < self.column or right > self.column + self.width:
            self.column = max(0, left - self.width // 3)
        self.message = ""

    def key(self, key, text=None):
        if self.editing:
            if key == 27:
                self.editing = False
                self.query = ""
                self.find_matches()
            elif key in (10, 13):
                self.editing = False
                self.jump()
            elif key in (curses.KEY_BACKSPACE, 127, 8):
                self.query = self.query[:-1]
                self.find_matches()
            elif (text is not None and text.isprintable()) or 32 <= key <= 126:
                self.query += text if text is not None else chr(key)
                self.find_matches()
            return None
        if key in (27, ord("q"), ord("f")):
            return "close"
        # Option+C sends either ESC c (Meta) or ç on common macOS layouts.
        if key in (ord("c"), ord("C"), ord("ç"), KEY_ALT_C):
            if not self.loaded:
                if not self.load_error:
                    self.message = self.t("Logs are still loading")
                return None
            return "copy" if key == ord("c") else "copy_all"
        if not self.loaded:
            return None
        if key in (curses.KEY_UP, ord("k")):
            self.scroll(-1)
        elif key in (curses.KEY_DOWN, ord("j")):
            self.scroll(1)
        elif key == curses.KEY_PPAGE:
            self.scroll(-max(1, self.height - 1))
        elif key == curses.KEY_NPAGE:
            self.scroll(max(1, self.height - 1))
        elif key in (curses.KEY_HOME, ord("g")):
            self.follow, self.top, self.column = False, 0, 0
        elif key in (curses.KEY_END, ord("G")):
            self.follow, self.top, self.column = True, self.max_top, 0
            return "refresh"
        elif key == ord(" "):
            self.follow = not self.follow
            if self.follow:
                self.top = self.max_top
                return "refresh"
        elif key in (curses.KEY_LEFT, ord("h")):
            self.pan(-8)
        elif key in (curses.KEY_RIGHT, ord("l")):
            self.pan(8)
        elif key == ord("/"):
            self.follow, self.editing, self.query, self.message = False, True, "", ""
            self.find_matches()
        elif key in (ord("n"), ord("N")):
            self.jump(1 if key == ord("n") else -1)
        return None

    def draw(self, win, color):
        win.erase()
        height, width = win.getmaxyx()
        def put(y, x, text, attr=0, limit=None):
            if 0 <= y < height and 0 <= x < width:
                try:
                    win.addstr(y, x, fit(text, max(0, min(width - x, limit if limit is not None else width - x))), attr)
                except curses.error:
                    pass
        if height < 10 or width < 40:
            put(0, 0, self.t("Resize to 40 x 10. Esc: return"))
            win.refresh()
            return
        digits = max(3, len(str(len(self.lines))))
        data_x = digits + 5
        self.set_viewport(height - 5, width - data_x - 2)
        border = color(1)
        put(0, 0, "┌" + "─" * (width - 2) + "┐", border)
        for y in range(1, height - 3):
            put(y, 0, "│", border)
            put(y, width - 1, "│", border)
        put(height - 3, 0, "└" + "─" * (width - 2) + "┘", border)
        if not self.loaded:
            badge = self.t("FAILED" if self.load_error else "LOADING")
        else:
            badge = self.t("FOLLOW" if self.follow else "PAUSED")
        put(0, 2, f" {self.title} ", color(1) | curses.A_BOLD, width - text_width(badge) - 8)
        badge_color = 3 if self.follow else 2
        if not self.loaded and self.load_error:
            badge_color = 4
        put(0, width - text_width(badge) - 4, f" {badge} ", color(badge_color) | curses.A_BOLD)
        end = min(len(self.lines), self.top + self.height)
        status = self.t("Lines {start}-{end}/{total}  |  Column {column}", start=self.top + 1 if self.lines else 0, end=end, total=len(self.lines), column=self.column + 1)
        if not self.loaded and not self.load_error:
            status += self.t("  |  Loading up to {limit} history lines...", limit=HISTORY_LIMIT)
        put(1, 2, status, curses.A_DIM, width - 4)
        pattern = self.pattern()
        active = self.matches[self.match_index] if self.match_index >= 0 else None
        for y, line_number in enumerate(range(self.top, end), 2):
            line = self.lines[line_number]
            put(y, 2, f"{line_number + 1:>{digits}} │ ", color(5) | curses.A_BOLD if line_number == active else curses.A_DIM)
            visible = slice_clean_cells(line, self.column, self.width)
            put(y, data_x, visible, limit=self.width)
            if pattern:
                match_style = color(8 if line_number == active else 7) | curses.A_BOLD
                for offset, length in _visible_matches(line, pattern, self.column, self.width):
                    put(y, data_x + offset, slice_clean_cells(visible, offset, length), match_style, length)
        if not self.lines and self.loaded:
            put(2, data_x, self.t("No stored logs. New output will appear here."), curses.A_DIM, self.width)
        feedback = self.message
        if self.load_error:
            load_failure = self.t("Log read failed: {error}", error=self.load_error)
            feedback = f"{feedback}  |  {load_failure}" if self.loaded and feedback else load_failure
        if self.editing or self.query:
            counter = self.t("{current}/{total} matching lines", current=self.match_index + 1, total=len(self.matches))
            prompt = "/ " + self.query + ("█" if self.editing else "")
            prompt_width = max(1, width - text_width(counter) - 5)
            if text_width(prompt) > prompt_width:
                prompt = slice_cells(prompt, text_width(prompt) - prompt_width, prompt_width)
            put(height - 2, 1, prompt, color(2), prompt_width)
            put(height - 2, width - text_width(counter) - 2, counter, color(5))
        else:
            put(height - 2, 1, feedback or self.t("Trackpad/wheel scrolls. G or Space resumes live output."), color(2), width - 2)
        if feedback and self.query and not self.editing:
            put(1, max(2, width - text_width(feedback) - 3), feedback, color(2), width - 5)
        keys = "↑↓/jk scroll  PgUp/Dn page  ←→ pan  / search  n/N next/prev  c copy  Option+c/C all  G tail  Esc back"
        if width < 90:
            keys = "jk scroll  / search  n/N next/prev  c copy  C all  G tail  Esc back"
        if width < 68:
            keys = "jk scroll  / find  c copy  C all  Esc back"
        if self.editing:
            keys = "Enter find  Esc clear search"
        keys = self.t(keys)
        if not self.editing and self.language == "en" and width >= 110:
            keys = keys.replace("Esc back", "L lang  Esc back")
        put(height - 1, 1, keys, color(2), width - 2)
        win.refresh()
