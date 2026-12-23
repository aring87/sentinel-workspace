"""The Hunt side of Query clients: choose a hunt, fill in what it looks for, and see every client against every query
(hunts does the work, client_grid draws it). It shares the client list, Run and Cancel with the page (query_page)."""
from datetime import datetime
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import filedialog, ttk

from . import client_query as fleet
from . import hunts
from . import log_analytics
from . import result_table
from . import ui_kit as kit
from .client_grid import ClientGrid
from .client_query import RANGES, ROW_LIMITS
from .desktop_theme import COLORS, FONTS, px
from .paths import DOCS, HUNTS
from .rule_builder_page import elapsed_text, last_period, plural

MAX_CELLS, MIN_ROWS = 40000, 200  # What one list draws at once.
SUBTITLE = "Every client against every query. Queries only read: nothing in any tenant changes."
LEGEND = "Select a number for its rows, or a query's name for every client's rows."
FILTERS = (("all", "All"), ("hits", "Hits"), ("unsure", "Not sure"))


class HuntView:
    def __init__(self, page, parent, data_dir):
        self.page, self.app, self.folder = page, page.app, Path(data_dir) / "hunts"
        self.hunts, self.problems, self.hunt = [], [], None
        self.typed, self.fields = {}, {}  # Hunt file -> what was typed in it; input -> (variable, entry) on show.
        self.jobs, self.clients, self.states = [], [], {}  # The run on show; (query number, target) -> outcome.
        self.ran, self.finished = {}, False
        self.answered = {}  # Target -> how many of its queries came back.
        self.rows_frame = self.tree = None
        self.build_form(parent); self.build_results(parent)

    # ------------------------------------------------------------- layout
    def build_form(self, parent):
        self.form = kit.Card(parent, padding=14)
        body = self.form.body
        bar = ttk.Frame(body, style="Card.TFrame"); bar.pack(side="bottom", fill="x", pady=(px(8), 0))
        top = ttk.Frame(body, style="Card.TFrame"); top.pack(fill="x")
        self.choice = tk.StringVar()
        self.box = ttk.Combobox(top, textvariable=self.choice, state="readonly", width=34)
        self.box.bind("<MouseWheel>", lambda event: "break")
        self.box.bind("<<ComboboxSelected>>", lambda event: self.pick())
        kit.tooltip(self.box, "A hunt is a saved set of queries")
        for text, command in (("My hunts folder", self.open_folder), ("View queries", self.view_queries)):
            kit.link(top, text, command, COLORS["accent"], COLORS["accent_hover"], COLORS["card"]).pack(side="right", padx=(px(14), 0))
        self.box.pack(side="left", fill="x", expand=True)  # Hunts have long names; the links keep their room.
        # What the hunt is for, or what has to be put right first.
        self.about = self.line(body); self.about.pack(fill="x", pady=(px(6), px(4)))
        self.area = kit.ScrollArea(body); self.area.frame.pack(fill="x")
        self.area.inner.columnconfigure(1, weight=1)
        self.range, self.limit = tk.StringVar(), tk.StringVar(value="100")
        self.boxes = [self.box]
        for label, variable, values, width, tip in (
                ("Time range", self.range, list(RANGES), 13, "How far back every query of the hunt reads"),
                ("Rows per client", self.limit, [f"{value:,}" for value in ROW_LIMITS], 6,
                 "The most rows each query reads from each client. A + after a number means there are more.")):
            ttk.Label(bar, text=label, style="Field.TLabel").pack(side="left", padx=(0, px(8)))
            box = ttk.Combobox(bar, textvariable=variable, values=values, state="readonly", width=width)
            box.pack(side="left", padx=(0, px(20))); box.bind("<MouseWheel>", lambda event: "break")
            kit.tooltip(box, tip); self.boxes.append(box)
        bar.lift()

    @staticmethod
    def line(parent):
        """One line of small text, shortened to fit, with all of it in a tooltip. Write it with put()."""
        label = tk.Label(parent, font=FONTS["small"], fg=COLORS["muted"], bg=COLORS["card"], bd=0, anchor="w", width=1)
        label.whole = ""; kit.tooltip(label, "")
        label.bind("<Configure>", lambda event: HuntView.put(label, label.whole), add="+")
        return label

    @staticmethod
    def put(label, text, colour=None):
        label.whole = text
        shown = kit.ellipsize(text, kit.font(label, "small"), label.winfo_width() - px(4)) if label.winfo_width() > 1 else text
        label.tooltip_text = text if shown != text else ""
        if label.cget("text") != shown: label.configure(text=shown)
        if colour: label.configure(fg=COLORS[colour])

    def build_results(self, parent):
        self.card = kit.Card(parent, padding=14)
        body = self.card.body
        self.bar = ttk.Frame(body, style="Card.TFrame"); self.bar.pack(fill="x", pady=(0, px(6)))
        self.save_button = ttk.Button(self.bar, text="Save…", command=self.save, style="Small.Secondary.TButton")
        self.save_button.pack(side="right")
        kit.tooltip(self.save_button, "Save the grid, every query's rows, and what was run, in a new folder")
        self.tick_button = ttk.Button(self.bar, text="Tick clients with hits", command=self.tick_hits, style="Small.Secondary.TButton")
        self.tick_button.pack(side="right", padx=(0, px(8)))
        self.bar.bind("<Configure>", lambda event: self.tick_button.configure(
            text="Tick clients with hits" if event.width > px(520) else "Tick hits"), add="+")
        kit.tooltip(self.tick_button, "Tick only the clients where something was found, for the next hunt or query")
        self.notice = tk.StringVar(); self.banner = kit.Banner(body, self.notice, tone="danger")
        self.summary = self.line(body); self.summary.pack(fill="x", pady=(0, px(6)))
        self.hint = self.line(body); self.hint.pack(side="bottom", fill="x", pady=(px(6), 0))
        self.put(self.summary, SUBTITLE); self.put(self.hint, LEGEND)
        self.filter = tk.StringVar(value="all")
        self.filters = kit.Segmented(self.bar, self.filter, FILTERS, enabled=lambda: self.finished, compact=True)
        self.filters.pack(side="left"); self.filter.trace_add("write", lambda *args: self.render())
        self.back = kit.link(self.bar, "←  All queries", self.show_grid, COLORS["accent"], COLORS["accent_hover"], COLORS["card"])
        self.heading = ttk.Label(self.bar, style="Field.TLabel", width=1)
        self.reuse = ttk.Button(self.bar, text="Edit as one query", command=self.edit_query, style="Small.Secondary.TButton")
        kit.tooltip(self.reuse, "Open this query under One query, to change it and run it on the ticked clients")
        self.grid = ClientGrid(body, self.square, self.point, self.open_square)
        self.grid.frame.pack(fill="both", expand=True)
        self.empty = kit.EmptyOverlay(self.grid.frame, icon="search"); self.empty.line.configure(width=px(240))

    # ------------------------------------------------------------- the hunt
    def load(self):
        """Read the hunt files again, keeping the one chosen and what was typed."""
        if self.page.running(): return
        self.remember()
        self.hunts, self.problems = hunts.load(HUNTS, self.folder)
        self.box.configure(values=[hunt["title"] for hunt in self.hunts])
        before = self.hunt["path"] if self.hunt else str(HUNTS / "same-alert.yml")  # What the page is most needed for.
        found = next((hunt for hunt in self.hunts if hunt["path"] == before), next(iter(self.hunts), None))
        if found != self.hunt: self.show_hunt(found)
        self.say_problems()

    def pick(self):
        self.remember()
        self.show_hunt(self.hunts[self.box.current()]); self.box.selection_clear()
        self.clear(); self.page.render_clients(); self.page.sync(); self.focus()

    def remember(self):
        if self.hunt: self.typed[self.hunt["path"]] = {key: variable.get() for key, (variable, _) in self.fields.items()}

    def show_hunt(self, hunt):
        same = self.hunt and hunt and hunt["path"] == self.hunt["path"]
        self.hunt = hunt
        for child in self.area.inner.winfo_children(): child.destroy()
        self.fields = {}
        self.choice.set(hunt["title"] if hunt else ""); self.say_problems()
        if not hunt: return
        if not same: self.range.set(next(label for label, seconds in RANGES.items() if seconds == hunt["seconds"]))
        typed = self.typed.get(hunt["path"], {})
        for row, (key, spec) in enumerate(hunt["inputs"].items()):
            ttk.Label(self.area.inner, text=spec["label"] + (" *" if spec["required"] else ""), style="Field.TLabel").grid(
                row=row, column=0, sticky="w", padx=(0, px(12)), pady=px(3))
            variable = tk.StringVar(value=typed.get(key, ""))
            entry = ttk.Entry(self.area.inner, textvariable=variable)
            entry.grid(row=row, column=1, sticky="ew", padx=(0, px(4)), pady=px(3))
            entry.bind("<Return>", lambda event: self.page.run() or "break")
            entry.bind("<FocusIn>", lambda event, place=row: self.area.canvas.yview_moveto(place / max(1, len(hunt["inputs"]))), add="+")
            hint = "  ·  ".join(filter(None, (spec["hint"], "several, with spaces or commas between" if spec["type"].endswith("_list") else "",
                                              "needed" if spec["required"] else "")))
            kit.placeholder(entry, variable, hint)
            variable.trace_add("write", lambda *args, e=entry: self.typing(e))
            self.fields[key] = variable, entry
        # As tall as its boxes, up to three of them; with more, it scrolls.
        self.area.inner.update_idletasks(); needed = self.area.inner.winfo_reqheight() if hunt["inputs"] else 1
        self.area.canvas.configure(height=min(needed, needed * 3 // max(3, len(hunt["inputs"])))); self.area.changed()

    def typing(self, entry):
        if str(entry.cget("style")) == "Error.TEntry": entry.configure(style="TEntry"); self.say_problems()

    def say_problems(self):
        """The hunt's description, or, before it, the hunt files that can't be used and why."""
        text = "  ".join(f"{name} can't be used: {why}" for name, why in self.problems)
        self.put(self.about, text or (self.hunt["description"] if self.hunt else ""), "warning" if text else "muted")

    def focus(self):
        entry = next((entry for _, entry in self.fields.values()), self.box)
        entry.focus_set()

    def open_folder(self):
        """The folder for the analyst's own hunts, made on first use with how to write one."""
        try:
            if not self.folder.is_dir():
                self.folder.mkdir(parents=True)
                (self.folder / "How to write a hunt.txt").write_text((DOCS / "HUNTS.md").read_text(encoding="utf-8"), encoding="utf-8")
        except OSError as error:
            kit.alert(self.app.root, "My hunts folder", "The folder couldn't be made.", details=str(error)); return
        self.app.open_path(self.folder, "My hunts folder")

    def view_queries(self, hunt=None):
        """Every query of the hunt, to read before running it."""
        hunt = hunt or self.hunt
        if not hunt: return
        window = tk.Toplevel(self.app.root); window.title(hunt["name"]); window.configure(bg=COLORS["card"])
        body = ttk.Frame(window, style="Card.TFrame", padding=px(20)); body.pack(fill="both", expand=True)
        ttk.Label(body, text=hunt["name"], style="CardTitle.TLabel").pack(anchor="w")
        actions, (close,) = kit.action_row(body, close=("Close", window.destroy)); actions.pack(side="bottom", fill="x", pady=(px(12), 0))
        frame, text = kit.text_area(body, 20, readonly=True, wrap="none"); frame.pack(fill="both", expand=True, pady=(px(10), 0))
        parts = []
        for number, query in enumerate(hunt["queries"], 1):
            notes = [f"// {number}. {query['name']}", query["description"] and "// " + query["description"], "// Reads " + ", ".join(query["tables"])
                     + (f"  ·  {', '.join(query['techniques'])}" if query["techniques"] else "")]
            parts.append("\n".join(filter(None, notes + [query["query"]])))
        kit.set_text(text, "\n\n\n".join(parts)); actions.lift()
        kit.place_dialog(window, self.app.root, 820, 600, 480, 320); kit.modal(window, self.app.root, window.destroy, focus=text)

    # ------------------------------------------------------------- state
    def sync(self):
        page = self.page
        if self.ran and self.ran["session"] is not self.app.session: self.clear()  # Signed out.
        idle, problem = not self.app.busy, page.blocker()
        for box in self.boxes: box.configure(state="readonly" if idle else "disabled")
        for _, entry in self.fields.values(): entry.configure(state="normal" if idle else "disabled")
        self.save_button.configure(state="normal" if idle and self.finished else "disabled")
        self.tick_button.configure(state="normal" if idle and self.finished and self.hit_targets() else "disabled")
        self.reuse.configure(state="normal" if idle else "disabled")
        if self.jobs or page.running(): return
        if problem: self.empty.show(problem[0], problem[1], busy=problem[2])
        elif not self.hunt: self.empty.show("No hunt could be read. Open My hunts folder to check the files.")
        else:
            queries = len(self.hunt["queries"])
            count = queries * len(page.selected)
            wait = count / log_analytics.RATE * log_analytics.RATE_SECONDS
            self.empty.show(f"{queries} {'query' if queries == 1 else 'queries'} on "
                            f"{plural(len(page.selected), 'ticked client')}, all in one run."
                            + (f" That takes at least {elapsed_text(wait)}, the fastest Log Analytics allows." if count > log_analytics.RATE else ""))

    def clear(self):
        self.jobs, self.clients, self.states, self.ran, self.finished, self.answered = [], [], {}, {}, False, {}
        self.put(self.summary, SUBTITLE); self.put(self.hint, LEGEND); self.say(""); self.grid.set([], []); self.show_grid()
        for value, label in FILTERS: self.filters.set_label(value, label)
        self.filters.render()

    def say(self, text, action=None):
        self.notice.set(text); self.banner.set_action(*(action or ()))
        if text and not self.banner.winfo_manager(): self.banner.pack(fill="x", pady=(0, px(8)), before=self.summary)
        elif not text: self.banner.pack_forget()

    def client_results(self, target):
        return [self.states.get((number, target)) for number in range(len(self.jobs))]

    def hit_targets(self):
        return {client["target"] for client in self.clients if hunts.standing(self.client_results(client["target"])) == hunts.HITS}

    def client_status(self, target):
        """(text, tag) for the client list, or None when the run on show doesn't have the client."""
        results = self.client_results(target)
        if not any(results): return ("Waiting", "") if target in self.answered else None
        if not self.finished: return f"{self.answered[target]} of {len(results)}", ""
        hits = sum(result["kind"] == hunts.HITS for result in results)
        if hits: return f"Hits in {hits} of {len(results)}", ""
        if len({result["label"] for result in results}) == 1 and results[0]["kind"] in (fleet.FAILED, fleet.SKIPPED, fleet.CANCELLED):
            return results[0]["label"], "danger" if results[0]["kind"] == fleet.FAILED else "muted"
        return ("Nothing found", "muted") if hunts.standing(results) == hunts.CLEAN else ("Not sure", "")

    def details(self, target):
        """(heading, what to do, Azure's answer) for a client whose results need explaining, or None."""
        found = [(job, result) for job, result in zip(self.jobs, self.client_results(target))
                 if isinstance(result, dict) and result["kind"] not in (hunts.HITS, hunts.CLEAN)]
        if not found: return None
        same = {result["message"] for _, result in found}
        text = found[0][1]["message"] if len(same) == 1 else "\n\n".join(f"{job['name']}: {result['label']}." for job, result in found)
        return self.client_status(target)[0], text, "\n\n".join(dict.fromkeys(result["raw"] for _, result in found if result["raw"]))

    # ------------------------------------------------------------- run
    def start(self, hunt, typed, seconds):
        """Run ``hunt`` on the ticked clients with ``typed`` in its inputs, for an alert found in the last ``seconds``:
        it reads at least that far back. An input still needed is asked for here."""
        self.page.mode.set("hunt")
        hunt = next((other for other in self.hunts if other["path"] == hunt["path"]), None)  # The files were just read again.
        if not hunt: return
        self.typed[hunt["path"]] = dict(typed)
        self.clear(); self.show_hunt(hunt)
        self.range.set(next(label for label, value in RANGES.items() if value == max(seconds, hunt["seconds"])))
        self.run()

    def run(self):
        page, session, hunt = self.page, self.app.session, self.hunt
        if not hunt: return
        self.say_problems(); self.remember()
        try: jobs, left_out, values = hunts.fill(hunt, self.typed[hunt["path"]])
        except hunts.InputError as error:
            entry = self.fields[error.key][1]
            entry.configure(style="Error.TEntry"); entry.focus_set(); self.put(self.about, str(error), "danger"); return
        seconds, limit = RANGES[self.range.get()], int(self.limit.get().replace(",", ""))
        clients, cancel = page.chosen(), threading.Event()
        page.cancel = cancel
        self.clear()
        self.jobs, self.clients = jobs, clients
        self.answered = {client["target"]: 0 for client in fleet.split(clients)[1]}
        started = time.monotonic()
        self.render(); page.render_clients(); self.progress_text(cancel)

        def progress(number, target, result):  # On a worker thread.
            self.app.call_soon(lambda: self.progressed(cancel, number, target, result))

        def task():  # Never raises, as query_page's own.
            try: return hunts.run(session, clients, jobs, seconds, limit, cancel, progress), None
            except Exception as error: return None, error

        def done(answer):
            results, error = answer
            page.cancel = None
            if self.app.session is not session: self.clear(); page.update(); return
            if error is not None:
                self.clear(); page.render_clients(); page.sync()
                self.say("The hunt didn't run. " + str(error), page.sign_in_action(error)); return
            self.states, self.finished = results, True
            self.ran = dict(session=session, hunt=hunt, left_out=left_out, values=values, seconds=seconds, limit=limit,
                            stamp=datetime.now(), took=time.monotonic() - started, cancelled=cancel.is_set())
            self.show_finished(); page.render_clients(); page.sync()
        self.app.work(f"Hunting in {plural(len(self.answered), 'client')}…", task, done, page="query")
        page.sync()

    def progressed(self, cancel, number, target, result):
        if self.page.cancel is not cancel: return  # A late message from a run that ended.
        self.states[number, target] = result or "Running…"
        self.grid.refresh_soon()
        if result is None: return
        self.answered[target] += 1
        self.page.show_state(target); self.progress_text(cancel)

    def progress_text(self, cancel):
        done, hits = sum(self.answered.values()), len({target for (_, target), result in self.states.items()
                                                       if isinstance(result, dict) and result["kind"] == hunts.HITS})
        text = "Cancelling…" if cancel.is_set() else (f"{done:,} of {len(self.answered) * len(self.jobs):,} queries answered"
                                                      f"  ·  hits at {plural(hits, 'client')} so far")
        self.put(self.summary, text); self.app.status.set(text)

    def show_finished(self):
        """Clients with hits first, and a line that says how many are sure to be clear and how many aren't."""
        order = {client["target"]: hunts.rank(self.client_results(client["target"])) for client in self.clients}
        self.clients.sort(key=lambda client: (order[client["target"]], client["target"].casefold()))
        kinds = [self.standing(client["target"]) for client in self.clients]
        for value, label in FILTERS:
            self.filters.set_label(value, f"{label} ({len(kinds) if value == 'all' else kinds.count(value)})")
        hits, sure = kinds.count("hits"), kinds.count("clean")
        ran = self.ran
        self.put(self.summary, f"Hits at {hits} of {plural(len(kinds), 'client')}  ·  {sure} clear  ·  {len(kinds) - hits - sure} not sure  ·  "
                 f"{last_period(ran['seconds'])}  ·  ran {ran['stamp']:%H:%M}, took {elapsed_text(ran['took'])}"
                 + (f"  ·  left out, no input: {', '.join(query['name'] for query in ran['left_out'])}" if ran["left_out"] else ""))
        self.filters.render(); self.render()
        self.app.flash(("Cancelled: hits at " if ran["cancelled"] else "Hunt finished: hits at ") + plural(hits, "client") + ".",
                       "warning" if ran["cancelled"] else "success")

    # ------------------------------------------------------------- results
    def standing(self, target):
        return {hunts.HITS: "hits", hunts.CLEAN: "clean"}.get(hunts.standing(self.client_results(target)), "unsure")

    def render(self):
        """The grid with the clients the filter leaves."""
        only = self.filter.get() if self.finished else "all"
        rows = [(client["target"], client["target"]) for client in self.clients if only in ("all", self.standing(client["target"]))]
        self.grid.set(rows, [job["name"] for job in self.jobs] if rows else [])
        if rows: self.empty.hide()
        elif self.jobs: self.empty.show("No client has hits." if only == "hits" else "Every client gave a sure answer.")

    def square(self, target, number):
        return hunts.cell(self.states.get((number, target)))

    def point(self, target, number):
        """What the square under the pointer says, in words."""
        result = self.states.get((number, target)) if target is not None else None
        text = LEGEND
        if isinstance(result, dict):
            text = f"{target}  ·  {self.jobs[number]['name']}: {result['label']}." + (" " + result["message"] if result["message"] else "")
        self.put(self.hint, text)

    def open_square(self, target, number):
        if target is None:
            found = [result for client in self.clients if isinstance(result := self.states.get((number, client["target"])), dict) and result["rows"]]
            if found: self.show_rows(number, found, plural(len(found), "client"))
            else: self.put(self.hint, f"{self.jobs[number]['name']}: no rows from any client.")
            return
        result = self.states.get((number, target))
        if not isinstance(result, dict): return
        if result["rows"]: self.show_rows(number, [result], target)
        elif result["kind"] != hunts.CLEAN:
            kit.alert(self.app.root, f"{target}: {result['label']}", result["message"] or "The full message is below.",
                      details=result["raw"] or None, tone="danger" if result["kind"] == fleet.FAILED else "info")

    def show_rows(self, number, outcomes, whose):
        headings, rows, total = result_table.combined(outcomes, MAX_CELLS, MIN_ROWS)
        if self.rows_frame is not None: self.rows_frame.destroy()
        self.opened = number
        for widget in (self.grid.frame, self.filters, self.save_button, self.tick_button): widget.pack_forget()
        self.back.pack(side="left"); self.reuse.pack(side="right"); self.heading.pack(side="left", fill="x", expand=True, padx=(px(14), px(8)))
        self.heading.configure(text=f"{self.jobs[number]['name']}  ·  {whose}: {total:,} row" + ("" if total == 1 else "s")
                               + (f", showing {len(rows):,}; Save has them all" if len(rows) < total else ""))
        self.rows_frame, self.tree, _ = result_table.build(self.card.body, headings, rows)
        self.rows_frame.pack(fill="both", expand=True)
        self.tree.bind("<Escape>", lambda event: self.show_grid()); self.tree.bind("<BackSpace>", lambda event: self.show_grid())
        self.put(self.hint, "Ctrl+C copies the selected rows. Esc goes back to all queries.")
        self.tree.focus_set()

    def show_grid(self):
        if self.rows_frame is None: return
        self.rows_frame.destroy(); self.rows_frame = self.tree = None
        for widget in (self.back, self.heading, self.reuse): widget.pack_forget()
        self.filters.pack(side="left"); self.grid.frame.pack(fill="both", expand=True)
        self.save_button.pack(side="right"); self.tick_button.pack(side="right", padx=(0, px(8)))
        self.put(self.hint, LEGEND); self.grid.canvas.focus_set()

    def edit_query(self):
        """Take the open query to One query, with what was filled in, to change it and run it again."""
        self.page.take_query(self.jobs[self.opened]["text"], self.ran.get("seconds"))

    def tick_hits(self):
        self.page.tick(self.hit_targets())

    def save(self):
        if self.app.busy or not self.finished: return
        folder = filedialog.askdirectory(parent=self.app.root, title="Save the hunt's results in", initialdir=str(Path.home() / "Downloads"))
        if not folder: return
        ran = self.ran
        try: saved = hunts.export(folder, ran["hunt"], self.jobs, ran["left_out"], ran["values"], self.clients, self.states, ran)
        except OSError as error:
            kit.alert(self.app.root, "Save the hunt's results", "The files couldn't be written.", details=str(error)); return
        self.app.flash("Saved in " + saved.name + ".")
