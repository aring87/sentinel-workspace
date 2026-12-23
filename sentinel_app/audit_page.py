"""Audit: read-only checks of one client's workspace: one of the rule library's enabled targets, or a workspace the
sign-in reaches through Lighthouse that the library doesn't have (Query clients finds those for both pages).

Each audit reads with the current sign-in (Lighthouse reaches every delegated workspace from the managing tenant)
and changes nothing. Log sources is the first: the tables receiving data and the data connectors, with the agents online. A new audit
adds its name and description to AUDITS, and its reader and table to run() and render()."""
from datetime import datetime
from pathlib import Path
import re
import tkinter as tk
from tkinter import filedialog, ttk

from . import ui_kit as kit
from .catalog_page import plural
from .client_query import placed
from .desktop_theme import px
from . import connectors
from .log_sources import DAYS, read_sources, write_connectors_csv, write_csv
from .rules_page import friendly_stamp, link_search

SUBTITLE = "Read-only checks of one client's workspace, with your current sign-in. Nothing in the workspace changes."
AUDITS = {"Log sources": ("log_sources", f"The tables that received data in the last {DAYS} days, every data connector and "
                                         "whether its data arrives, and the machines online on the Azure Monitor Agent.")}
COLUMNS = (("table", "Table", 260, True), ("last", "Last data", 170, False), ("mb", f"MB in {DAYS} days", 110, False),
           ("connectors", "Connector", 240, True))
CONNECTOR_COLUMNS = (("name", "Connector", 280, True), ("status", "Status", 130, False), ("last", "Last data", 150, False),
                     ("receiving", "Receiving", 200, True), ("silent", f"No data in {DAYS} days", 200, True))
TONES = {connectors.RECEIVING: "success", connectors.SILENT: "warning", connectors.UNSURE: "neutral", connectors.SET_UP: "info"}
VIEWS = (("tables", "Tables"), ("connectors", "Connectors"))


def megabytes(value):
    return f"{value:,.1f}" if value >= 0.1 or not value else "<0.1"


def agents_text(result):
    """'Windows agents online: 14 (13 not sending Security Events) · Linux agents online: 2'."""
    windows = f"Windows agents online: {result['windows']}"
    if result["windows"]:
        windows += (f" ({result['not_sending']} not sending Security Events)" if result["not_sending"]
                    else " (all sending Security Events)")
    return windows + f"  ·  Linux agents online: {result['linux']}"


class Shown:
    """The list on show, whichever it is, for the search box."""

    def __init__(self, page): self._page = page
    def __getattr__(self, name): return getattr(self._page.tree, name)


class AuditPage:
    def __init__(self, app, parent):
        self.app = app
        self.result = None   # The last audit's result for the client it ran on.
        self.targets = {}    # Target name -> library client row, for the picker.
        card = self.card = kit.Card(parent, "Audit", SUBTITLE, icon="activity")
        card.frame.pack(fill="both", expand=True)
        self.summary = card.subtitle_var
        # Not in app.controls: sync() decides when these are usable.
        self.run_button = ttk.Button(card.actions, text="Run audit", command=self.run, style="Primary.TButton")
        self.run_button.pack(side="right")
        kit.tooltip(self.run_button, "Read the chosen client's workspace now (F5)")
        self.save_button = ttk.Button(card.actions, text="Save CSV…", command=self.save, style="Secondary.TButton")
        self.save_button.pack(side="right", padx=(0, px(8)))
        kit.tooltip(self.save_button, "Save the list on show as a CSV file")
        body = card.body
        picker = ttk.Frame(body, style="Card.TFrame"); picker.pack(fill="x", pady=(0, px(10)))
        ttk.Label(picker, text="Client", style="Card.TLabel").pack(side="left", padx=(0, px(8)))
        self.client = tk.StringVar()
        self.client_box = ttk.Combobox(picker, textvariable=self.client, values=[], state="readonly", width=48)
        self.client_box.pack(side="left")
        self.client_box.bind("<<ComboboxSelected>>", lambda event: self.client_chosen())
        kit.tooltip(self.client_box, "The rule library's enabled clients, and the other clients your sign-in reaches "
                                     "through Lighthouse.")
        ttk.Label(picker, text="Audit", style="Card.TLabel").pack(side="left", padx=(px(20), px(8)))
        self.audit = tk.StringVar(value=next(iter(AUDITS)))
        self.audit_box = ttk.Combobox(picker, textvariable=self.audit, values=list(AUDITS), state="readonly", width=24)
        self.audit_box.pack(side="left")
        self.audit.trace_add("write", lambda *args: self.client_chosen())
        self.hint = tk.StringVar(value=AUDITS[self.audit.get()][1])
        kit.wrap_to_parent(ttk.Label(body, textvariable=self.hint, style="Hint.TLabel", justify="left", width=1),
                           minimum=px(200)).pack(fill="x", pady=(0, px(8)))
        self.agents = tk.StringVar()
        self.agents_label = ttk.Label(body, textvariable=self.agents, style="Strong.TLabel")
        self.agents_label.pack(anchor="w", pady=(0, px(10)))
        find = ttk.Frame(body, style="Card.TFrame"); find.pack(fill="x", pady=(0, px(10)))
        self.view = tk.StringVar(value="tables")
        self.views = kit.Segmented(find, self.view, VIEWS, enabled=lambda: self.shown() is not None)
        self.views.pack(side="left", padx=(0, px(10)))
        self.search = tk.StringVar()
        self.search_entry = ttk.Entry(find, textvariable=self.search)
        self.search_entry.pack(side="left", fill="x", expand=True)
        app.inputs.append(self.search_entry)  # Searching stays possible while a task runs.
        kit.placeholder(self.search_entry, self.search, "Search tables and connectors  (Ctrl+F)", search=True)
        # view -> (frame, tree, empty state). The one on show is self.tree and self.empty.
        self.tables = dict(tables=kit.table(body, COLUMNS, height=12, sort=True),
                           connectors=kit.table(body, CONNECTOR_COLUMNS, height=12, sort=True, marker=True, icon="activity"))
        self.table_frame, self.tree, self.empty = self.tables["tables"]
        self.table_frame.pack(fill="both", expand=True)
        self.render_soon = kit.debounce(card.frame, 150, self.render)
        link_search(self.search_entry, Shown(self), self.render_soon)
        self.view.trace_add("write", lambda *args: self.show_view())
        self.search.trace_add("write", self.render_soon)
        self.update()

    # ------------------------------------------------------------- state
    def visible(self):
        return self.app.current_page() == "audit"

    def opened(self):
        """The Audit page was chosen: read the saved GitHub library if none is loaded, then list its clients."""
        library = self.app.catalog_page
        if library.snapshot is None and not library.error.get() and not self.app.busy and not library.loading:
            self.app.root.after_idle(library.auto_load)
        page = self.app.query_page
        if page.unsure: page.looked = None  # Opening the page again tries again.
        page.update()  # It looks for the clients the library doesn't have, once for each sign-in.
        self.update()

    def show_view(self):
        self.table_frame.pack_forget()
        self.table_frame, self.tree, self.empty = self.tables[self.view.get()]
        self.table_frame.pack(fill="both", expand=True); self.render()

    def reached(self):
        """The clients Query clients found beside the library's, in the shape of a library client."""
        rows = self.app.queries.roster if self.app.queries else []
        return [dict(target=row["target"], name=row["client"], raw=row["raw"]) for row in rows if row["note"] == "Not in library"]

    def update(self):
        """The rule library or the sign-in changed: list the clients again and redraw."""
        snapshot = self.app.catalog_page.snapshot
        clients = [client for client in (snapshot or {}).get("clients", []) if client.get("state") == "Enabled"]
        found = self.app.queries.found if self.app.queries else []
        clients = [dict(client, raw=placed(client.get("raw") or {}, found)) for client in clients]
        self.targets = {client["target"]: client for client in clients + self.reached()}
        names = sorted(self.targets, key=str.casefold)
        if list(self.client_box.cget("values")) != names: self.client_box.configure(values=names)
        if self.client.get() not in self.targets: self.client.set("")
        if self.result and self.result["target"] not in self.targets: self.result = None
        self.render()

    def sync(self):
        idle = not self.app.busy
        self.client_box.configure(state="readonly" if idle and self.targets else "disabled")
        self.audit_box.configure(state="readonly" if idle else "disabled")
        self.run_button.configure(state="normal" if idle and self.app.session and self.client.get() in self.targets
                                  else "disabled")
        self.save_button.configure(state="normal" if idle and self.shown() else "disabled")

    def blocker(self):
        """Why no audit can run yet, as (message, action, busy), or None."""
        app, library = self.app, self.app.catalog_page
        if self.targets and app.session is not None: return None
        if library.loading: return ("Reading the rule library…", None, True)
        if app.busy and app.signed_in(): return ("Finding the clients your sign-in reaches…", None, True)
        if library.snapshot is None:
            if library.error.get():
                return ("The rule library couldn't be read. Open the Rule library to see why.",
                        ("Open Rule library", lambda: (app.show_page("rules"), app.rule_view.set("repository"))), False)
            text, action = library.empty_state()
            if not app.signed_in(): text, action = "", ("Go to Connect", lambda: app.show_page("connect"))
            return (("Load the rule library to choose one of its clients, or sign in on Connect to choose any client you reach. " + text).strip(),
                    action, False)
        if not self.targets: return ("The rule library has no enabled clients, and your sign-in reaches no other.", None, False)
        if app.session is None:
            return ("Sign in on Connect, with the account that reaches the clients, to run an audit.",
                    ("Go to Connect", lambda: app.show_page("connect")), False)
        return None

    def shown(self):
        """The result on screen: the last one, for the client and audit chosen now."""
        result = self.result
        return result if result and result["target"] == self.client.get() and result["audit"] == self.audit.get() else None

    def client_chosen(self):
        self.hint.set(AUDITS[self.audit.get()][1])
        self.search.set("")
        self.render()

    # ------------------------------------------------------------- run
    def run(self):
        target = self.targets.get(self.client.get())
        if self.app.busy or target is None or self.app.session is None: return
        audit, session = self.audit.get(), self.app.session
        def done(result):
            self.result = dict(result, audit=audit)
            self.render()
        self.app.work(f"Reading the log sources of {target['target']}…", lambda: read_sources(session, target), done,
                      page="audit", failed="Couldn't read the client's workspace")

    def render(self):
        self.render_soon.cancel()
        self.tree.delete(*self.tree.get_children())
        result, problem = self.shown(), self.blocker()
        for value, label in VIEWS: self.views.set_label(value, f"{label} ({len(result[value])})" if result else label)
        self.views.render()
        self.agents.set(agents_text(result) if result else "")
        if not result:
            self.summary.set(SUBTITLE)
            if problem:
                text, action, busy = problem; self.empty.show(text, action, busy=busy)
            elif not self.client.get():
                self.empty.show("Choose a client, then select Run audit.")
            else:
                self.empty.show(f"Select Run audit to read {self.client.get()}'s workspace.", ("Run audit", self.run))
            self.sync(); return
        needle, on_tables = self.search.get().strip().casefold(), self.view.get() == "tables"
        rows = result[self.view.get()]
        for index, row in enumerate(rows):
            if on_tables:
                values, options = (row["name"], friendly_stamp(row["last_seen"]), megabytes(row["mb"]), ", ".join(row.get("connectors", ()))), {}
            else:
                values = (row["name"], row["status"], friendly_stamp(row["last"]), ", ".join(row["receiving"]), ", ".join(row["silent"]))
                options = dict(image=kit.dot(TONES[row["status"]], self.tree))
            if needle and needle not in " ".join(values).casefold(): continue
            self.tree.insert("", "end", iid=str(index), values=values, **options)
        kit.sort_items(self.tree)  # A heading the analyst sorted by stays sorted.
        count, live = len(rows), sum(row["status"] == connectors.RECEIVING for row in result["connectors"])
        self.summary.set(f"{result['target']}  ·  {result['workspace'] or 'its workspace'}  ·  "
                         f"{plural(len(result['tables']), 'table')} with data in the last {DAYS} days"
                         + ("  ·  connectors couldn't be read" if result["connectors_problem"] else
                            f"  ·  {live} of {plural(len(result['connectors']), 'connector')} receiving data")
                         + ("  ·  Log Analytics returned part of the answer" if result.get("partial") else ""))
        if self.tree.get_children(): self.empty.hide()
        elif not on_tables and result["connectors_problem"]:
            self.empty.show("The connectors couldn't be read. " + result["connectors_problem"], ("Try again", self.run))
        elif not on_tables and not count: self.empty.show(f"{result['target']}'s workspace has no data connector installed.")
        elif count: self.empty.show(f"No {'table' if on_tables else 'connector'} matches “{self.search.get().strip()}”.", ("Clear search", lambda: self.search.set("")))
        else: self.empty.show(f"No table in {result['target']}'s workspace received data in the last {DAYS} days.")
        self.sync()

    def save(self):
        result = self.shown()
        if self.app.busy or not result: return
        stamp, on_tables = datetime.now().strftime("%Y%m%d-%H%M"), self.view.get() == "tables"
        name = re.sub(r'[<>:"/\\|?*]+', "-", result["target"])  # One that is told apart by its workspace has a slash.
        path = filedialog.asksaveasfilename(parent=self.app.root, title="Save the log sources" if on_tables else "Save the connectors",
                                            initialdir=str(Path.home() / "Downloads"),
                                            initialfile=f"{'log-sources' if on_tables else 'connectors'}-{name}-{stamp}.csv",
                                            defaultextension=".csv", filetypes=(("CSV", "*.csv"),))
        if not path: return
        (write_csv if on_tables else write_connectors_csv)(path, result)
        self.app.flash("Saved " + Path(path).name + ".")
