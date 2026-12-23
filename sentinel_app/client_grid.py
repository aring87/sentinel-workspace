"""The hunt results grid: a client on each line and a query in each column, every square coloured by what it says.
The client names and the query names stay in view while the rest scrolls, which Tk's Treeview can't do (nor colour one
cell), so it is drawn on a canvas, and only the part on screen: a hundred clients by a dozen queries stays quick."""
import tkinter as tk
from tkinter import ttk

from . import ui_kit as kit
from .desktop_theme import COLORS, FONTS, TONES, px

NAME, COLUMN, ROW, HEAD_LINES = 190, 118, 28, 3  # 96-DPI px, and lines of a query's name.
TONE = dict(neutral=(COLORS["muted"], None), success=(COLORS["muted"], None), danger=("#FFFFFF", COLORS["danger"]),
            warning=TONES["warning"], error=(COLORS["danger"], None))


class ClientGrid:
    """``square(row key, column)`` gives (text, tone) and ``name_tone(row key)`` a colour name or None. ``choose(row
    key, column)`` is called when the square with the focus changes, ``open(row key, column)`` for a click or Enter on
    one, with None as the row key for a query's heading."""

    def __init__(self, parent, square, choose, open_square):
        self.square, self.choose, self.open_square = square, choose, open_square
        self.rows, self.columns = [], []   # [(key, name)] and [query name].
        self.focus, self.hover, self.pending = None, None, None  # (row, column) numbers; row -1 is the heading.
        self.x = self.y = 0
        self.frame = tk.Frame(parent, bg=COLORS["card"], bd=0, highlightthickness=1, highlightbackground=COLORS["line"],
                              highlightcolor=COLORS["line"])
        self.canvas = canvas = tk.Canvas(self.frame, bg=COLORS["card"], highlightthickness=0, bd=0, takefocus=1,
                                         width=px(300), height=px(80))
        self.down = ttk.Scrollbar(self.frame, orient="vertical", command=lambda *args: self.scroll("y", *args))
        self.across = ttk.Scrollbar(self.frame, orient="horizontal", command=lambda *args: self.scroll("x", *args))
        canvas.grid(row=0, column=0, sticky="nsew")
        self.frame.rowconfigure(0, weight=1); self.frame.columnconfigure(0, weight=1)
        self.show_down = kit.autohide(self.down, lambda: self.down.grid(row=0, column=1, sticky="ns"))
        self.show_across = kit.autohide(self.across, lambda: self.across.grid(row=1, column=0, sticky="ew"))
        canvas.bind("<Configure>", lambda event: self.refresh_soon())
        canvas.bind("<MouseWheel>", lambda event: self.wheel("y", event))
        canvas.bind("<Shift-MouseWheel>", lambda event: self.wheel("x", event))
        canvas.bind("<Motion>", self.moved); canvas.bind("<Leave>", lambda event: self.point(None))
        canvas.bind("<Button-1>", self.clicked)
        canvas.bind("<Return>", lambda event: self.enter() or "break"); canvas.bind("<space>", lambda event: self.enter() or "break")
        for key, down, right in (("<Up>", -1, 0), ("<Down>", 1, 0), ("<Left>", 0, -1), ("<Right>", 0, 1), ("<Prior>", -10, 0),
                                 ("<Next>", 10, 0), ("<Home>", -10**6, 0), ("<End>", 10**6, 0)):
            canvas.bind(key, lambda event, d=down, r=right: self.step(d, r) or "break")
        canvas.bind("<FocusIn>", lambda event: self.ring(True)); canvas.bind("<FocusOut>", lambda event: self.ring(False))

    # ------------------------------------------------------------- contents
    def set(self, rows, columns):
        """Show these clients and queries. The place and the focus stay when only the clients' order changed."""
        key = self.rows[self.focus[0]][0] if self.focus and 0 <= self.focus[0] < len(self.rows) else None
        if columns != self.columns: self.x = self.y = 0; self.focus = key = None
        self.rows, self.columns = list(rows), list(columns)
        if key is not None:
            place = next((number for number, row in enumerate(self.rows) if row[0] == key), None)
            self.focus = None if place is None else (place, self.focus[1])
        self.hover = None
        self.refresh_soon()

    def refresh_soon(self):
        """Draw again once the events waiting are done, so a burst of answers is drawn once."""
        if self.pending is None: self.pending = self.canvas._root().after_idle(self.draw)

    # ------------------------------------------------------------- places
    def sizes(self):
        """(name column, query column, line, heading, room across, room down)."""
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        name, head = px(NAME), kit.font(self.canvas, "strong_small").metrics("linespace") * HEAD_LINES + px(12)
        column = max(px(COLUMN), (width - name) // max(1, len(self.columns)))  # A few queries share the spare width.
        return name, min(column, px(220)), px(ROW), head, max(1, width - name), max(1, height - head)

    def limits(self):
        name, column, line, head, across, down = self.sizes()
        return max(0, column * len(self.columns) - across), max(0, line * len(self.rows) - down)

    def at(self, x, y):
        """The (row, column) under a point, row -1 in the heading, column -1 on a client's name; None outside."""
        name, column, line, head, *_ = self.sizes()
        across = -1 if x < name else (x - name + self.x) // column
        down = -1 if y < head else (y - head + self.y) // line
        if across >= len(self.columns) or down >= len(self.rows) or (across, down) == (-1, -1): return None
        return down, across

    # ------------------------------------------------------------- scrolling
    def move_to(self, x, y):
        most_x, most_y = self.limits()
        x, y = max(0, min(most_x, int(x))), max(0, min(most_y, int(y)))
        if (x, y) != (self.x, self.y): self.x, self.y = x, y; self.refresh_soon()

    def scroll(self, axis, command, amount, unit=None):
        name, column, line, head, across, down = self.sizes()
        whole = column * len(self.columns) if axis == "x" else line * len(self.rows)
        size, page = (column, across) if axis == "x" else (line, down)
        now = self.x if axis == "x" else self.y
        place = float(amount) * whole if command == "moveto" else now + int(amount) * (page if unit == "pages" else size)
        self.move_to(place if axis == "x" else self.x, place if axis == "y" else self.y)

    def wheel(self, axis, event):
        self.scroll(axis, "scroll", -3 if event.delta > 0 else 3, "units")
        return "break"

    def see(self, row, column):
        name, wide, line, head, across, down = self.sizes()
        x = min(self.x, column * wide) if (column + 1) * wide - self.x <= across else (column + 1) * wide - across
        y = min(self.y, row * line) if (row + 1) * line - self.y <= down else (row + 1) * line - down
        self.move_to(x, y)

    # ------------------------------------------------------------- mouse and keyboard
    def point(self, place):
        if place == self.hover: return
        self.hover = place
        self.canvas.configure(cursor="hand2" if place and place[1] >= 0 else "")
        shown = place if place and place[0] >= 0 and place[1] >= 0 else self.focus
        self.choose(*((self.rows[shown[0]][0], shown[1]) if shown else (None, None)))
        self.refresh_soon()

    def moved(self, event):
        self.point(self.at(event.x, event.y))

    def clicked(self, event):
        self.canvas.focus_set()
        place = self.at(event.x, event.y)
        if place is None or place[1] < 0: return
        if place[0] < 0: self.open_square(None, place[1]); return
        self.focus = place; self.refresh_soon(); self.enter()

    def enter(self):
        if self.focus: self.open_square(self.rows[self.focus[0]][0], self.focus[1])

    def step(self, down, right):
        if not self.rows or not self.columns: return
        row, column = self.focus or (0, 0)
        if self.focus: row, column = row + down, column + right
        self.focus = max(0, min(len(self.rows) - 1, row)), max(0, min(len(self.columns) - 1, column))
        self.see(*self.focus); self.choose(self.rows[self.focus[0]][0], self.focus[1]); self.refresh_soon()

    def ring(self, on):
        self.frame.configure(highlightbackground=COLORS["accent"] if on else COLORS["line"])
        if on and self.focus is None and self.rows and self.columns: self.focus = (0, 0)
        self.refresh_soon()

    # ------------------------------------------------------------- drawing
    def draw(self):
        self.pending = None
        canvas = self.canvas
        try:
            if not canvas.winfo_exists(): return
        except tk.TclError: return
        canvas.delete("all")
        if not self.rows or not self.columns: self.show_down(0, 1); self.show_across(0, 1); return
        name, column, line, head, across, down = self.sizes()
        most_x, most_y = self.limits()
        self.x, self.y = min(self.x, most_x), min(self.y, most_y)
        body, small = kit.font(canvas, "body"), kit.font(canvas, "small")
        width = name + across
        first, last = self.y // line, min(len(self.rows), (self.y + down) // line + 1)
        left, right = self.x // column, min(len(self.columns), (self.x + across) // column + 1)
        focused = canvas.focus_get() is canvas if canvas.winfo_ismapped() else False
        for row in range(first, last):
            top = head + row * line - self.y
            if row % 2: canvas.create_rectangle(0, top, width, top + line, fill=COLORS["stripe"], width=0)
            for number in range(left, right):
                text, tone = self.square(self.rows[row][0], number)
                ink, fill = TONE[tone]
                x = name + number * column - self.x
                if fill: canvas.create_rectangle(x + px(4), top + px(3), x + column - px(4), top + line - px(3), fill=fill, width=0)
                if (row, number) in (self.hover, self.focus if focused else None):
                    canvas.create_rectangle(x + px(2), top + px(1), x + column - px(3), top + line - px(2), outline=COLORS["accent"])
                canvas.create_text(x + column // 2, top + line // 2, fill=ink, font=FONTS["strong_small" if tone == "danger" else "small"],
                                   text=kit.ellipsize(text, small, column - px(16)))
        # The names and headings go over whatever scrolled under them.
        canvas.create_rectangle(0, head, name, head + down, fill=COLORS["card"], width=0)
        for row in range(first, last):
            top = head + row * line - self.y
            if row % 2: canvas.create_rectangle(0, top, name, top + line, fill=COLORS["stripe"], width=0)
            canvas.create_text(px(12), top + line // 2, anchor="w", fill=COLORS["ink"], font=FONTS["body"],
                               text=kit.ellipsize(self.rows[row][1], body, name - px(20)))
        canvas.create_rectangle(0, 0, width, head, fill=COLORS["raised"], width=0)
        for number in range(left, right):
            x = name + number * column - self.x
            canvas.create_text(x + column // 2, head // 2, width=column - px(12), justify="center", font=FONTS["strong_small"],
                               fill=COLORS["accent"] if self.hover == (-1, number) else COLORS["ink_2"],
                               text=self.heading(self.columns[number], column - px(12)))
        canvas.create_rectangle(0, 0, name, head, fill=COLORS["raised"], width=0)
        canvas.create_text(px(12), head // 2, anchor="w", text="Client", font=FONTS["strong_small"], fill=COLORS["ink_2"])
        canvas.create_line(0, head, width, head, fill=COLORS["line"]); canvas.create_line(name, 0, name, head + down, fill=COLORS["line"])
        whole_x, whole_y = max(1, column * len(self.columns)), max(1, line * len(self.rows))
        self.show_across(self.x / whole_x, min(1, (self.x + across) / whole_x))
        self.show_down(self.y / whole_y, min(1, (self.y + down) / whole_y))

    def heading(self, text, width):
        """A query's name in at most HEAD_LINES lines."""
        measure, lines = kit.font(self.canvas, "strong_small").measure, [""]
        for word in text.split():
            longer = (lines[-1] + " " + word).strip()
            if measure(longer) <= width or not lines[-1]: lines[-1] = longer
            else: lines.append(word)
        if len(lines) > HEAD_LINES: lines = lines[:HEAD_LINES - 1] + [" ".join(lines[HEAD_LINES - 1:])]
        return "\n".join(kit.ellipsize(line, kit.font(self.canvas, "strong_small"), width) for line in lines)
