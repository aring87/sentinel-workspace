"""Query clients: every client's alerts, to start from (alerts_page); one read-only KQL query against every client in the rule library, or the clients ticked, with
the rows of all of them in one list (client_query does the work); or a hunt, a saved set of queries (hunt_page).
All share the client list, Run and Cancel."""
from datetime import datetime
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import filedialog, ttk

from . import client_query as fleet
from . import kql_check
from . import kql_parser
from . import query_runner
from . import result_table
from . import rule_tuning
from . import ui_kit as kit
from .alerts_page import AlertsView
from .assignment_dialog import ClientPicker
from .client_query import CANCELLED, FAILED, OK, RANGES, ROW_LIMITS, SKIPPED
from .desktop_theme import COLORS, FONTS, TONES, px
from .gov_onboarding import GOV_CLOUD
from .hunt_page import HuntView
from .kql_editor import KqlEditor, fix_label
from .rule_builder_page import KQL_DELAY, elapsed_text, last_period, plural

DEFAULT_RANGE, DEFAULT_LIMIT = "Last 24 hours", 100
MAX_CELLS, MIN_ROWS = 40000, 200  # What the list draws at once, so a big answer doesn't freeze the window.
NAMED = 3          # Clients the banner names of each kind; the client list beside it always has every one.
CHECK_LINE = "The query is checked as you type. Shift+Enter runs it."
CLIENT_COLUMNS = (("target", "Client", 130, True), ("status", "Status", 110, True))
CLIENTS_WIDTH = 330  # The client column, 96-DPI px; the query and its results share the rest.
SUBTITLE = "Every client's rows in one list. Queries only read: nothing in any tenant changes."


def lowered(label):
    """'No access' -> 'no access', for the middle of a sentence; 'GCC High' stays."""
    return label if label[:2].isupper() else label[:1].lower() + label[1:]


def named(results, say=lambda result: result["client"]["target"]):
    """'acme-primary, beta-primary, far-primary and 4 more (see the client list)'."""
    names = [say(result) for result in results]
    if len(names) > NAMED + 1: return ", ".join(names[:NAMED]) + f" and {len(names) - NAMED} more (see the client list)"
    return ", ".join(names)


def problems_text(outcomes, limit):
    """What the banner says: the clients whose rows are missing or incomplete, and why. '' when there are none."""
    pick = lambda status: [result for result in outcomes if result["status"] == status]
    why = lambda result: f"{result['client']['target']} ({lowered(result['label'])})"
    kinds = (("No results", pick(FAILED), why), ("Not queried", pick(SKIPPED), why),
             ("Cancelled before answering", pick(CANCELLED), None),
             (f"Cut off at {limit:,} rows, with more to read", [result for result in outcomes if result["more"]], None),
             ("Only part of the answer came back", [result for result in outcomes if result["partial"]], None))
    return "\n".join(f"{heading}: " + (named(found, say) if say else named(found)) + "." for heading, found, say in kinds if found)


class QueryPage(ClientPicker):
    locked = False  # ClientPicker: the ticks can change whenever no task runs.

    def __init__(self, app, parent, data_dir):
        self.app = app
        self.roster, self.selected, self.known = [], set(), set()  # known: those that started ticked.
        self.found, self.looked, self.unsure = [], None, False  # Workspaces the sign-in reaches; the session asked; it failed.
        self.states = {}       # Target -> 'Waiting', 'Running…' or its outcome, for the run on show.
        self.visible = {}      # Row in the client list -> target.
        self.outcomes = None   # The last run's, and dict(session, seconds, limit, stamp, took) about it.
        self.ran = {}
        self.cancel = None     # Set to stop the run under way.
        self.kql_job = None
        self.frame = self.tree = None
        # The query over its results, with the clients beside both: the list keeps its height in a short window.
        parent.columnconfigure(0, weight=1); parent.columnconfigure(1, minsize=px(CLIENTS_WIDTH))
        parent.rowconfigure(1, weight=2, uniform="query"); parent.rowconfigure(2, weight=3, uniform="query")
        self.mode = tk.StringVar(value="alerts")
        kit.Segmented(parent, self.mode, (("alerts", "Alerts"), ("query", "One query"), ("hunt", "Hunt")), enabled=lambda: not app.busy,
                      compact=True).grid(row=0, column=0, sticky="w", pady=(0, px(8)))
        self.build_query(parent)
        self.hunt = HuntView(self, parent, data_dir)
        self.alerts = AlertsView(self, parent)
        self.build_clients(parent)
        self.build_results(parent)
        for card, row in ((self.query_card, 1), (self.hunt.form, 1), (self.card, 2), (self.hunt.card, 2)):
            card.frame.grid(row=row, column=0, sticky="nsew", padx=(0, px(12)), pady=(0, px(12) if row == 1 else 0))
            if card is not self.hunt.form: card.frame.pack_propagate(False)  # The window decides how tall each is.
        self.alerts.card.frame.grid(row=1, column=0, rowspan=2, sticky="nsew", padx=(0, px(12))); self.alerts.card.frame.pack_propagate(False)
        self.mode.trace_add("write", lambda *args: self.switch())
        self.show_mode()
        parent.bind("<Destroy>", self.destroyed, add="+")
        self.update()

    # ------------------------------------------------------------- layout
    def build_query(self, parent):
        card = self.query_card = kit.Card(parent, padding=14)
        body = card.body
        # Packed first, so these rows keep their room in a short window.
        bar = ttk.Frame(body, style="Card.TFrame"); bar.pack(side="bottom", fill="x", pady=(px(8), 0))
        line = tk.Frame(body, bg=COLORS["card"], bd=0); line.pack(side="bottom", fill="x", pady=(px(4), 0))
        frame, self.text = kit.text_area(body, 4, undo=True, placeholder="Write or paste a KQL query, for example:\n"
                                         "SigninLogs | where ResultType != 0 | summarize count() by UserPrincipalName")
        frame.pack(fill="both", expand=True)
        self.editor = KqlEditor(self.text, self.app.ui_state.get("kql_theme"))
        self.editor.changed = self.check_kql
        self.text.bind("<<Modified>>", self.edited, add="+")
        self.text.bind("<Shift-Return>", lambda event: self.run() or "break")
        self.kql_fix = kit.link(line, "", self.fix_kql, COLORS["accent"], COLORS["accent_hover"], COLORS["card"])
        self.kql_line = tk.Label(line, text=CHECK_LINE, font=FONTS["small"], fg=COLORS["muted"], bg=COLORS["card"],
                                 justify="left", anchor="w", bd=0, width=1)
        self.kql_line.pack(side="left", fill="x", expand=True)
        kit.tooltip(self.kql_line, "")
        self.range, self.limit = tk.StringVar(value=DEFAULT_RANGE), tk.StringVar(value=f"{DEFAULT_LIMIT:,}")
        self.boxes = []
        for label, variable, values, width, tip in (
                ("Time range", self.range, list(RANGES), 13, "How far back the query can read. A time filter in the query "
                                                             "narrows it further; it can't reach past this."),
                ("Rows per client", self.limit, [f"{value:,}" for value in ROW_LIMITS], 6,
                 "The most rows read from each client. A client with more is marked as cut off.")):
            ttk.Label(bar, text=label, style="Field.TLabel").pack(side="left", padx=(0, px(8)))
            box = ttk.Combobox(bar, textvariable=variable, values=values, state="readonly", width=width)
            box.pack(side="left", padx=(0, px(20))); box.bind("<MouseWheel>", lambda event: "break")
            kit.tooltip(box, tip); self.boxes.append(box)
        line.lift(); bar.lift()  # Tab goes as the page reads: the query, then the rows under it.

    def build_clients(self, parent):
        card = kit.Card(parent, padding=14)
        card.frame.grid(row=0, column=1, rowspan=3, sticky="nsew")
        card.frame.pack_propagate(False); card.frame.configure(width=px(CLIENTS_WIDTH))
        body = card.body
        bar = ttk.Frame(body, style="Card.TFrame"); bar.pack(side="bottom", fill="x", pady=(px(10), 0))
        foot = ttk.Frame(body, style="Card.TFrame"); foot.pack(side="bottom", fill="x", pady=(px(6), 0))
        self.search = tk.StringVar()
        self.search_entry = ttk.Entry(body, textvariable=self.search); self.search_entry.pack(fill="x", pady=(0, px(8)))
        self.app.inputs.append(self.search_entry)
        kit.placeholder(self.search_entry, self.search, "Search clients  (Ctrl+F)", search=True)
        self.why_link = kit.link(foot, "Show details", self.show_details, COLORS["accent"], COLORS["accent_hover"],
                                 COLORS["card"])  # Packed when the client selected has some.
        self.count = tk.StringVar()
        kit.wrap_to_parent(ttk.Label(foot, textvariable=self.count, style="Hint.TLabel", justify="left", width=1),
                           minimum=px(120)).pack(side="left", fill="x", expand=True)
        self.clients_frame, self.clients, self.empty = kit.table(body, CLIENT_COLUMNS, height=4, check=True,
                                                                 menu=self.client_menu)
        self.clients_frame.pack(fill="both", expand=True)
        self.pickable()
        self.clients.bind("<Return>", lambda event: self.show_details() or "break")
        self.clients.bind("<<TreeviewSelect>>", lambda event: self.offer_details(), add="+")
        self.filter = kit.debounce(self.clients, 150, self.render_clients)
        for key in ("<Down>", "<Return>"): self.search_entry.bind(key, lambda event: self.filter.flush(), add="+")
        kit.link_search(self.search_entry, self.clients)
        self.search.trace_add("write", self.filter)
        self.run_button = ttk.Button(bar, text="Run query", command=self.run, style="Primary.TButton")
        self.run_button.pack(side="right", fill="x", expand=True)
        kit.tooltip(self.run_button, "")
        self.cancel_button = ttk.Button(bar, text="Cancel", command=self.stop, style="Secondary.TButton")  # Packed while it runs.
        foot.lift(); bar.lift()

    def build_results(self, parent):
        card = self.card = kit.Card(parent, "Results", SUBTITLE, padding=14)
        self.summary = card.subtitle_var
        self.save_button = ttk.Button(card.actions, text="Save CSV…", command=self.save, style="Secondary.TButton")
        self.save_button.pack(side="right")
        kit.tooltip(self.save_button, "Save every row with its client, and a line for each client without rows")
        self.tick_button = ttk.Button(card.actions, text="Tick clients with rows", style="Secondary.TButton",
                                      command=lambda: self.tick(self.with_rows()))
        self.tick_button.pack(side="right", padx=(0, px(8)))
        kit.tooltip(self.tick_button, "Tick only the clients that returned rows, for the next query or hunt")
        self.notice = tk.StringVar()
        self.banner = kit.Banner(card.body, self.notice, tone="warning")  # Packed when there is something to say.
        self.show_table([], [])

    # ------------------------------------------------------------- alerts, one query or a hunt
    def hunting(self):
        return self.mode.get() == "hunt"

    def show_mode(self):
        for card, mode in ((self.query_card, "query"), (self.card, "query"), (self.hunt.form, "hunt"), (self.hunt.card, "hunt"),
                           (self.alerts.card, "alerts")):
            card.frame.grid() if mode == self.mode.get() else card.frame.grid_remove()
        self.share_height()

    def share_height(self):
        """The query and its results share the page; a hunt's form is only as tall as what there is to fill in."""
        page, hunting = self.query_card.frame.master, self.hunting()
        self.run_button.tooltip_text = {"alerts": "Run the hunt on the ticked clients, with what the alert names",
                                        "hunt": "Run the hunt on the ticked clients (F5)"}.get(
            self.mode.get(), "Run the query on the ticked clients (F5, or Shift+Enter in the query)")
        page.rowconfigure(1, weight=0 if hunting else 2, uniform="" if hunting else "query")
        page.rowconfigure(2, weight=3, uniform="" if hunting else "query")

    def switch(self):
        """Each side keeps its own query, results and client statuses; the ticks are shared."""
        self.show_mode(); self.load_hunts()
        self.render_clients(); self.sync(); self.focus()

    def load_hunts(self):
        if self.mode.get() == "query": return
        self.hunt.load()
        if self.on_alerts(): self.alerts.list_hunts()

    def on_alerts(self):
        return self.mode.get() == "alerts"

    def focus(self):
        self.hunt.focus() if self.hunting() else self.alerts.focus() if self.on_alerts() else self.text.focus_set()

    def refresh(self):
        """F5: read the alerts again, or run what is on show."""
        self.alerts.load() if self.on_alerts() else self.run()

    def with_rows(self):
        return {result["client"]["target"] for result in self.outcomes or () if result["rows"]}

    def tick(self, targets):
        """Tick only these clients, so what is run next goes to all of them together."""
        self.selected = {target for target in targets if target in self.targets and self.selectable(target)}
        self.search.set(""); self.render_clients(); self.sync()
        self.app.flash(f"{plural(len(self.selected), 'client')} ticked. The next query or hunt runs on them.")

    def take_query(self, query, seconds):
        kit.set_text(self.text, query)
        self.range.set(next((label for label, value in RANGES.items() if value == seconds), DEFAULT_RANGE))
        self.mode.set("query")

    def sign_in_action(self, error):
        return ("Go to Connect", lambda: self.app.show_page("connect")) if fleet.problem_of(error) == fleet.SIGN_IN else None

    # ------------------------------------------------------------- state
    def opened(self):
        """The page was chosen: read the saved GitHub library if none is loaded, then list its clients."""
        library = self.app.catalog_page
        if self.unsure: self.looked = None  # Opening the page again tries again.
        if library.snapshot is None and not library.error.get() and not self.app.busy and not library.loading:
            self.app.root.after_idle(library.auto_load)
        self.editor.set_theme(self.app.ui_state.get("kql_theme"))  # It may have been changed in the Rule builder.
        self.load_hunts()
        self.update()

    def update(self):
        """The rule library or the sign-in changed: list the clients again. A client that is new, or newly possible
        to query, starts ticked unless the library has it switched off; the others keep their tick or lack of one."""
        app, snapshot = self.app, self.app.catalog_page.snapshot
        listed = [row["id"] for row in app.subscriptions] if app.session is not None and app.subscriptions_listed else None
        if self.looked is not app.session: self.found, self.looked, self.unsure = [], None, False
        self.roster = [dict(row, raw=fleet.placed(row["raw"], self.found)) for row in fleet.roster(snapshot, listed)]
        if not app.catalog_page.loading:  # Until it is read, every client would look like one it doesn't have.
            self.roster = sorted(self.roster + fleet.delegated(self.found, self.roster), key=lambda row: row["target"].casefold())
        self.targets = {row["target"]: row for row in self.roster}
        if snapshot is not None or self.roster:  # Between two reads of the library the choice waits.
            usual = {row["target"] for row in self.roster if row["enabled"] and not row["blocked"]}
            self.selected = {target for target in self.selected | (usual - self.known)
                             if target in self.targets and self.selectable(target)}
            self.known = usual  # A client that leaves the list is new again when it returns.
        if self.outcomes is not None and self.ran["session"] is not app.session: self.clear_results()  # Signed out.
        self.render_clients(); self.sync()

    def look(self):
        """Once for each sign-in: find the workspaces Lighthouse delegates, for clients the library doesn't have. Then
        read the alerts, if they are on show."""
        app = self.app
        if self.looked is app.session and self.on_alerts() and not app.busy and app.current_page() == "query": self.alerts.load_once(); return
        here = app.current_page()
        if app.busy or self.looked is app.session or here not in ("query", "audit") or app.catalog_page.loading or \
                not app.signed_in() or getattr(app.session, "cloud", None) == GOV_CLOUD: return
        session = self.looked = app.session
        subscriptions, snapshot = list(app.subscriptions), app.catalog_page.snapshot

        def task():  # The library's clients can be queried whatever comes of this.
            try: return rule_tuning.find_clients(session, subscriptions or session.refresh_subscriptions(), snapshot)
            except (RuntimeError, OSError, ValueError): return None  # Azure's refusals (Stop), the network, a garbled answer.

        def done(found):
            if app.session is not session: return
            self.found, self.unsure = found or [], found is None
            self.update(); app.audit_page.update()  # Audit offers the same clients.
        app.work("Finding every client your sign-in reaches…", task, done, page=here)

    def blocker(self):
        """Why no query can run yet, as (message, action, busy), or None."""
        app, library = self.app, self.app.catalog_page
        if library.loading: return ("Reading the rule library…", None, True)
        if library.snapshot is None and not self.found:
            if library.error.get():
                return ("The rule library couldn't be read. Open the Rule library to see why.",
                        ("Open Rule library", lambda: (app.show_page("rules"), app.rule_view.set("repository"))), False)
            text, action = library.empty_state()
            return ("The clients come from the rule library. " + text, action, False)
        if not self.roster: return ("The rule library has no clients.", None, False)
        if app.session is None:
            return ("Sign in on Connect, with the account that reaches the clients, to query them.",
                    ("Go to Connect", lambda: app.show_page("connect")), False)
        if getattr(app.session, "cloud", None) == GOV_CLOUD:
            return (fleet.GOVERNMENT, ("Go to Connect", lambda: app.show_page("connect")), False)
        return None

    def running(self):
        return self.cancel is not None

    def sync(self):
        if self.outcomes is not None and self.ran["session"] is not self.app.session: self.clear_results()
        idle, problem, count = not self.app.busy, self.blocker(), len(self.selected)
        query = self.mode.get() == "query"
        ready = query or (self.hunt.hunt if self.hunting() else self.alerts.chosen and self.alerts.hunt())
        self.run_button.configure(text=f"{'Run' if query else 'Run hunt'} on {plural(count, 'client')}"
                                  if count and not problem and (ready or self.hunting()) else "Run query" if query else "Run hunt",
                                  state="normal" if idle and not problem and count and ready else "disabled")
        self.hunt.sync(); self.alerts.sync()
        self.app.root.after_idle(self.look)
        for box in self.boxes: box.configure(state="readonly" if idle else "disabled")
        self.save_button.configure(state="normal" if idle and self.outcomes else "disabled")
        self.tick_button.configure(state="normal" if idle and self.with_rows() else "disabled")
        if self.running() and not self.cancel_button.winfo_manager():
            self.cancel_button.configure(text="Cancel", state="normal")
            self.cancel_button.pack(side="right", padx=(0, px(8)))
        elif not self.running(): self.cancel_button.pack_forget()
        if self.outcomes is None and not self.running():
            if problem: self.results_empty.show(problem[0], problem[1], busy=problem[2])
            else: self.results_empty.show("Write a query, tick the clients, then select Run. Each row shows its client.")

    # ------------------------------------------------------------- query box
    def edited(self, event=None):
        """Colour the query at once and check it once typing pauses, as in the Rule builder."""
        if not self.text.edit_modified(): return
        self.text.edit_modified(False)
        self.editor.paint()
        if self.kql_job is not None: self.app.root.after_cancel(self.kql_job)
        self.kql_job = self.app.root.after(KQL_DELAY, self.check_kql)

    def check_kql(self):
        if self.kql_job is not None: self.app.root.after_cancel(self.kql_job)
        self.kql_job = None
        report = self.editor.check()
        text, tone = kql_check.summary(report) if report else (CHECK_LINE, "neutral")
        first, *more = text.splitlines()
        self.kql_line.configure(text=first + (f"  (+{len(more)} more)" if more else ""),
                                fg=COLORS["muted"] if tone == "neutral" else TONES[tone][0])
        self.kql_line.tooltip_text = text if more or tone != "neutral" else ""
        fixes = self.editor.fixes()
        self.kql_fix.configure(text=fix_label(fixes))
        if fixes and not self.kql_fix.winfo_manager():
            self.kql_fix.pack(side="right", padx=(px(12), 0), before=self.kql_line)
        elif not fixes: self.kql_fix.pack_forget()

    def fix_kql(self):
        if self.editor.apply(self.editor.fixes()): self.text.focus_set()

    # ------------------------------------------------------------- clients (ClientPicker)
    def selectable(self, target):
        return not self.targets[target]["blocked"]

    def invalidate(self):
        self.sync()

    def count_text(self):
        """'11 of 14 ticked · 2 can't be queried · 1 client file unreadable'."""
        if not self.roster: return ""
        blocked = sum(bool(row["blocked"]) for row in self.roster)
        hidden = len(self.selected - set(self.visible.values()))
        unread = len(fleet.unread_files(self.app.catalog_page.snapshot))
        return f"{len(self.selected)} of {len(self.roster)} ticked" + (f" · {hidden} hidden by search" if hidden else "") + \
            (f" · {blocked} can't be queried" if blocked else "") + \
            (" · couldn't check Lighthouse for clients missing from the library" if self.unsure else "") + \
            (f" · {plural(unread, 'client file')} unreadable (see Library issues)" if unread else "")

    def status(self, row):
        """(text, tag) for a client's Status cell: how the run on show went, else what to know before one."""
        if self.hunting():
            found = self.hunt.client_status(row["target"])
            if found: return found
        if self.on_alerts():
            found = self.alerts.client_status(row["target"])
            if found: return found
        state = self.states.get(row["target"]) if self.mode.get() == "query" else None
        if isinstance(state, str): return state, ""
        if state is not None:
            return state["label"], dict([(FAILED, "danger"), (SKIPPED, "muted"), (CANCELLED, "muted")]).get(state["status"], "")
        if row["blocked"]: return row["blocked"], "muted"
        if row["note"]: return row["note"], ""
        return ("", "") if row["enabled"] else ("Switched off", "muted")

    def render_clients(self):
        self.filter.cancel()
        focus = self.visible.get(self.clients.focus())
        self.clients.delete(*self.clients.get_children()); self.visible = {}
        term = self.search.get().strip().casefold()
        rows = list(enumerate(self.roster))
        if self.on_alerts(): rows.sort(key=lambda pair: self.alerts.order(pair[1]["target"]))
        for index, row in rows:
            if term and term not in " ".join((row["target"], row["client"], row["workspace"])).casefold(): continue
            text, tag = self.status(row)
            self.visible[str(index)] = row["target"]
            self.clients.insert("", "end", iid=str(index), image=self.box(row["target"]),
                                values=(row["target"], text), tags=(tag,) if tag else ())
            if row["target"] == focus: self.clients.focus(str(index)); self.clients.selection_set(str(index))
        if self.visible: self.empty.hide()
        elif self.roster: self.empty.show("No client matches your search.", ("Clear search", lambda: self.search.set("")))
        else: self.empty.show("No clients yet.")
        self.paint(); self.offer_details()

    def show_state(self, target):
        """Redraw one client's status in place, as its query starts or ends."""
        item = next((item for item, shown in self.visible.items() if shown == target), None)
        if item is None: return
        text, tag = self.status(self.targets[target])
        stripe = ("stripe",) if "stripe" in self.clients.item(item, "tags") else ()
        self.clients.item(item, tags=((tag,) if tag else ()) + stripe)
        self.clients.set(item, "status", text)
        self.offer_details()

    def details(self, target):
        """(heading, what to do, Azure's full answer) for a client with something to explain, or None."""
        row, state = self.targets.get(target), self.states.get(target) if self.mode.get() == "query" else None
        if row is None: return None
        if self.hunting() and (found := self.hunt.details(target)): return found
        if self.on_alerts() and (found := self.alerts.details(target)): return found
        if isinstance(state, dict) and state["status"] != OK: return state["label"], state["message"], state["raw"]
        if isinstance(state, dict) and state["partial"]:
            return state["label"], "Log Analytics returned only part of the answer: " + state["partial"], ""
        if isinstance(state, dict) and state["more"]:
            return state["label"], (f"The workspace has more rows than the {self.ran['limit']:,} read. Narrow or summarize the "
                                    "query, or raise Rows per client, then run it again."), ""
        if row["blocked"]: return row["blocked"], row["why"], ""
        if row["note"]:
            return (row["note"], row["why"] or "The client's subscription isn't in the list this sign-in sees. The query is "
                    "still tried. If it fails, check the client's Lighthouse delegation, or select Refresh beside "
                    "Subscription on Connect.", "")
        return None

    def offer_details(self):
        if self.details(self.visible.get(self.clients.focus())):
            if not self.why_link.winfo_manager(): self.why_link.pack(side="right")
        else: self.why_link.pack_forget()

    def show_details(self):
        target = self.visible.get(self.clients.focus())
        found = self.details(target)
        if not found: return
        label, message, raw = found
        kit.alert(self.app.root, f"{target}: {lowered(label)}",
                  message or "The full message is below.", details=raw or None,
                  tone="danger" if raw else "info")

    def client_menu(self, item):
        target = self.visible.get(item)
        return [("Tick only this client", lambda: self.only(target), self.can_pick() and self.selectable(target)),
                ("Show details…", self.show_details, bool(self.details(target)))]

    def only(self, target):
        self.selected = {target}; self.changed(self.visible)

    # ------------------------------------------------------------- run
    def chosen(self):
        """The clients to report on: those ticked. When every client that could be ticked is, the run is for all
        clients, so the ones it can't include are reported with it (not queried, and why)."""
        ticked = [row for row in self.roster if row["target"] in self.selected]
        if any(row["enabled"] and not row["blocked"] and row["target"] not in self.selected for row in self.roster):
            return ticked
        off = dict(blocked="Switched off", why="The library has this client switched off, so it starts unticked. Tick it to "
                   "query it too.")
        return [row if row["target"] in self.selected or row["blocked"] else dict(row, **off) for row in self.roster]

    def run(self):
        if self.app.busy or self.blocker() or not self.selected: return
        if self.on_alerts(): self.alerts.run_hunt(); return
        if self.hunting(): self.hunt.run(); return
        query = self.text.get("1.0", "end-1c")
        try:
            fleet.prepared(query, DEFAULT_LIMIT)  # An empty query or a dangling | is explained without asking Azure.
            errors = kql_parser.check(query).errors
            if errors: raise query_runner.Stop("Fix the query first. " + str(errors[0]))
        except query_runner.Stop as error:
            self.check_kql(); self.say(str(error), "danger"); self.text.focus_set(); return
        session, clients = self.app.session, self.chosen()
        seconds, limit = RANGES[self.range.get()], int(self.limit.get().replace(",", ""))
        cancel = self.cancel = threading.Event()
        self.clear_results()
        self.states = {row["target"]: "Waiting" for row in clients if not row["blocked"]}
        asked, started = len(self.states), time.monotonic()
        self.render_clients()
        self.results_empty.show(f"Querying {plural(asked, 'client')}…", busy=True)

        def progress(target, result):  # On a worker thread.
            self.app.call_soon(lambda: self.progressed(cancel, target, result))

        def task():  # Never raises: the page has its own state to put back, and says what went wrong itself.
            try: return fleet.run(session, clients, query, seconds, limit, cancel, progress), None
            except Exception as error: return None, error

        def done(answer):
            outcomes, error = answer
            self.cancel = None
            if self.app.session is not session: self.states = {}; self.update(); return
            if error is not None:
                self.states = {}; self.render_clients(); self.sync()
                self.say("The query didn't run. " + str(error), "danger", self.sign_in_action(error)); return
            self.ran = dict(session=session, seconds=seconds, limit=limit, stamp=datetime.now(),
                            took=time.monotonic() - started, cancelled=cancel.is_set())
            self.show(outcomes)
        self.app.work(f"Querying {plural(asked, 'client')}…", task, done, page="query")
        self.sync()

    def progressed(self, cancel, target, result):
        """A client's query was sent (``result`` is None) or answered. A late message from a run that ended is ignored."""
        if self.cancel is not cancel or target not in self.targets: return
        self.states[target] = result or "Running…"
        self.show_state(target)
        answered = sum(not isinstance(state, str) for state in self.states.values())
        if not cancel.is_set():
            text = f"{answered} of {plural(len(self.states), 'client')} answered…"
            self.results_empty.show(text, busy=True); self.app.status.set("Querying clients: " + text)

    def stop(self):
        """Cancel: queries under way are stopped and those waiting never start. Answers already in are kept."""
        if not self.running(): return
        self.cancel.set()
        self.cancel_button.configure(text="Cancelling…", state="disabled")
        self.app.status.set("Cancelling the queries…")
        if self.hunting(): self.hunt.progress_text(self.cancel)
        elif self.on_alerts(): self.alerts.progress_text(self.cancel)
        else: self.results_empty.show("Cancelling…", busy=True)

    def destroyed(self, event):
        """The window closed: stop the queries, so their processes don't outlive it."""
        if event.widget is self.card.frame.master and self.cancel is not None: self.cancel.set()

    # ------------------------------------------------------------- results
    def say(self, text, tone="warning", action=None):
        self.notice.set(text)
        self.banner.tone(tone); self.banner.set_action(*(action or ()))
        if text and not self.banner.winfo_manager(): self.banner.pack(fill="x", pady=(0, px(10)), before=self.frame)
        elif not text: self.banner.pack_forget()

    def clear_results(self):
        self.outcomes, self.ran, self.states = None, {}, {}
        self.summary.set(SUBTITLE); self.say("")
        self.show_table([], [])

    def show_table(self, headings, rows):
        """A new list for these columns (every query has its own), each row led by its client."""
        if self.frame is not None: self.frame.destroy()
        self.frame, self.tree, self.results_empty = result_table.build(self.card.body, headings, rows)
        self.frame.pack(fill="both", expand=True)

    def show(self, outcomes):
        """The rows of every client that answered, in one list, and a banner naming each that didn't."""
        self.outcomes = outcomes
        self.states = {result["client"]["target"]: result for result in outcomes}
        headings, rows, total = result_table.combined(outcomes, MAX_CELLS, MIN_ROWS)
        self.show_table(headings, rows)
        answered = [result for result in outcomes if result["status"] == OK]
        period = last_period(self.ran["seconds"])
        self.summary.set(f"{plural(total, 'row').replace(str(total), f'{total:,}', 1)} from {len(answered)} of "
                         f"{plural(len(outcomes), 'client')}  ·  {period}  ·  ran {self.ran['stamp']:%H:%M}, took "
                         + elapsed_text(self.ran["took"])
                         + (f"  ·  showing {len(rows):,}, shared between the clients; Save CSV has them all"
                            if len(rows) < total else ""))
        if not rows:
            self.results_empty.show(f"No rows in {period} from the {plural(len(answered), 'client')} that answered."
                                    if answered else "No client returned results. The reasons are above and in the client list.")
        failures = [result for result in outcomes if result["status"] == FAILED]
        sign_in = any(result["label"] == fleet.SIGN_IN for result in failures)
        self.say(problems_text(outcomes, self.ran["limit"]), "danger" if failures and not answered else "warning",
                 ("Go to Connect", lambda: self.app.show_page("connect")) if sign_in else None)
        self.render_clients(); self.sync()
        text = f"{'Cancelled' if self.ran['cancelled'] else 'Query finished'}: {self.summary.get().split('  ·  ')[0]}."
        self.app.flash(text, "warning" if failures or self.ran["cancelled"] else "success")

    def save(self):
        if self.app.busy or not self.outcomes: return
        path = filedialog.asksaveasfilename(parent=self.app.root, title="Save the query results",
                                            initialdir=str(Path.home() / "Downloads"),
                                            initialfile=f"client-query-{self.ran['stamp']:%Y%m%d-%H%M}.csv",
                                            defaultextension=".csv", filetypes=(("CSV", "*.csv"),))
        if not path: return
        try: fleet.write_csv(path, self.outcomes)
        except OSError as error:
            kit.alert(self.app.root, "Save the query results", "The file couldn't be written. If it is open in Excel, close "
                      "it there, then save again.", details=str(error)); return
        self.app.flash("Saved " + Path(path).name + ".")
