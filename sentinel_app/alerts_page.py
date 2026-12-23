"""The Alerts side of Query clients: every client's alerts by title. Choosing one ticks the clients that have it, and a
hunt runs on them with the alert's accounts and addresses filled in (alerts does the work, hunt_page runs the hunt)."""
from datetime import datetime
import threading
import tkinter as tk
from tkinter import ttk

from . import alerts
from . import client_query as fleet
from . import hunts
from . import ui_kit as kit
from . import live_rules, rule_schema
from .client_query import RANGES
from .desktop_theme import COLORS, px
from .fleet_drift import workspace_of
from .hunt_page import HuntView
from .rule_builder_page import last_period, plural
from .workspace_tools import read_client_rule

COLUMNS = (("title", "Alert", 118, True), ("severity", "Severity", 68, False), ("clients", "Clients", 58, False),
           ("alerts", "Alerts", 54, False), ("last", "Last seen", 90, False))
TONES = ("neutral", "info", "warning", "danger")  # By severity number.
FILTERS = (("all", "All"), ("several", "Several clients"), ("high", "High"))
SUBTITLE = "Every client's alerts, by title. Reading them changes nothing in any tenant."
CHOOSE = "Select an alert to tick the clients that have it and run a hunt on them."
REDRAW_MS = 600   # While answers arrive.
NAMED = 6         # Clients or values named in one line; its tooltip has them all.


def when(moment, today):
    """'14:05' today, else '22 Dec 14:05'."""
    if moment is None: return ""
    return f"{moment:%H:%M}" if moment.date() == today else f"{moment.day} {moment:%b %H:%M}"


class AlertsView:
    def __init__(self, page, parent):
        self.page, self.app = page, page.app
        self.states, self.found, self.ran = {}, [], {}  # Target -> outcome; alerts.group's list; dict(session, seconds, stamp).
        self.tried = None      # The session the list was read for by itself, once.
        self.asking = {}       # The clients of the read under way or on show: target -> True.
        self.chosen = None     # The alert selected, one of ``found``.
        self.rows, self.redraw = {}, None
        self.hunts, self.picked = [], False  # picked: the analyst chose the hunt, so no other is suggested for this alert.
        self.build(parent)

    # ------------------------------------------------------------- layout
    def build(self, parent):
        self.card = kit.Card(parent, padding=14); body = self.card.body
        bar = ttk.Frame(body, style="Card.TFrame"); bar.pack(fill="x", pady=(0, px(8)))
        self.filter = tk.StringVar(value="all")
        self.filters = kit.Segmented(bar, self.filter, FILTERS, enabled=lambda: bool(self.found), compact=True)
        self.filters.pack(side="left"); self.filter.trace_add("write", lambda *args: self.render())
        self.refresh_button = ttk.Button(bar, text="Refresh", command=self.load, style="Small.Secondary.TButton")
        self.refresh_button.pack(side="right"); kit.tooltip(self.refresh_button, "Read every client's alerts again (F5)")
        find = ttk.Frame(body, style="Card.TFrame"); find.pack(fill="x", pady=(0, px(8)))
        self.range = tk.StringVar(value="Last 24 hours")
        self.range_box = ttk.Combobox(find, textvariable=self.range, values=list(RANGES), state="readonly", width=13)
        self.range_box.pack(side="right", padx=(px(8), 0)); self.range_box.bind("<MouseWheel>", lambda event: "break")
        self.range_box.bind("<<ComboboxSelected>>", lambda event: (self.range_box.selection_clear(), self.load()))
        kit.tooltip(self.range_box, "How far back alerts are read. Changing it reads them again.")
        self.search = tk.StringVar(); self.search_entry = ttk.Entry(find, textvariable=self.search)
        self.search_entry.pack(side="left", fill="x", expand=True)
        kit.placeholder(self.search_entry, self.search, "Search alerts, products and accounts", search=True)
        self.summary = HuntView.line(body); self.summary.pack(fill="x", pady=(0, px(6))); HuntView.put(self.summary, SUBTITLE)
        # What to do with the alert selected. Always there, so the list doesn't move when one is.
        foot = ttk.Frame(body, style="Card.TFrame"); foot.pack(side="bottom", fill="x", pady=(px(10), 0))
        self.heading = ttk.Label(foot, text=CHOOSE, style="Field.TLabel", width=1); self.heading.pack(fill="x")
        kit.tooltip(self.heading, "")
        self.about = HuntView.line(foot); self.about.pack(fill="x", pady=(px(2), px(6)))
        choice = ttk.Frame(foot, style="Card.TFrame"); choice.pack(fill="x")
        ttk.Label(choice, text="Hunt", style="Field.TLabel").pack(side="left", padx=(0, px(8)))
        self.hunt_name = tk.StringVar()
        self.hunt_box = ttk.Combobox(choice, textvariable=self.hunt_name, state="readonly", width=20)
        kit.link(choice, "View queries", lambda: self.page.hunt.view_queries(self.hunt()), COLORS["accent"], COLORS["accent_hover"],
                 COLORS["card"]).pack(side="right", padx=(px(12), 0))
        self.hunt_box.pack(side="left", fill="x", expand=True); self.hunt_box.bind("<MouseWheel>", lambda event: "break")
        self.hunt_box.bind("<<ComboboxSelected>>", lambda event: self.pick_hunt())
        self.fills = HuntView.line(foot); self.fills.pack(fill="x", pady=(px(6), 0))
        self.frame, self.tree, self.empty = kit.table(body, COLUMNS, height=4, icon="shield", marker=True, menu=self.menu,
                                                      sort=lambda key, descending: self.render())
        self.frame.pack(fill="both", expand=True); self.empty.line.configure(width=px(240))
        self.tree.bind("<<TreeviewSelect>>", lambda event: self.select(), add="+")
        self.tree.bind("<Return>", lambda event: self.hunt_box.focus_set() or "break")
        self.filtering = kit.debounce(self.tree, 150, self.render)
        self.search.trace_add("write", self.filtering); kit.link_search(self.search_entry, self.tree)
        foot.lift()

    # ------------------------------------------------------------- state
    def sync(self):
        if self.ran and self.ran["session"] is not self.app.session: self.clear()  # Signed out.
        idle, problem = not self.app.busy, self.page.blocker()
        self.refresh_button.configure(state="normal" if idle and not problem else "disabled")
        self.range_box.configure(state="readonly" if idle and not problem else "disabled")
        self.hunt_box.configure(state="readonly" if idle and self.chosen else "disabled")
        self.filters.render()
        if self.found: return
        if problem: self.empty.show(problem[0], problem[1], busy=problem[2])
        elif self.page.running(): self.empty.show("Reading every client's alerts…", busy=True)
        elif not self.ran: self.empty.show("Read the alerts of every client.", ("Get alerts", self.load) if idle else None)

    def clear(self):
        self.states, self.found, self.ran, self.asking, self.chosen = {}, [], {}, {}, None
        HuntView.put(self.summary, SUBTITLE); self.render(); self.describe()

    def list_hunts(self):
        """The hunts, as the Hunt side just read them, keeping the one chosen here."""
        before = self.hunt()
        self.hunts = self.page.hunt.hunts
        self.hunt_box.configure(values=[hunt["title"] for hunt in self.hunts])
        kept = next((hunt for hunt in self.hunts if before and hunt["path"] == before["path"]), None)
        self.hunt_name.set((kept or self.page.hunt.hunt or {"title": ""})["title"])
        self.describe()

    def hunt(self):
        return next((hunt for hunt in self.hunts if hunt["title"] == self.hunt_name.get()), None)

    def focus(self):
        (self.tree if self.rows else self.search_entry).focus_set()

    # ------------------------------------------------------------- reading
    def load_once(self):
        """By itself the first time the page shows them after a sign-in; from then on with Refresh."""
        if self.tried is not self.app.session and self.app.session is not None and not self.page.blocker(): self.load()

    def load(self):
        page, session = self.page, self.app.session
        if self.app.busy or page.blocker(): return
        self.tried = session
        clients = [row for row in page.roster if row["enabled"]]  # Whatever is ticked: this list is of every client.
        seconds, cancel = RANGES[self.range.get()], threading.Event()
        page.cancel = cancel
        self.states, self.found, self.asking = {}, [], {client["target"]: True for client in fleet.split(clients)[1]}
        self.ran = dict(session=session, seconds=seconds, stamp=None)
        title = self.chosen and self.chosen["title"]
        self.render(); page.render_clients(); self.progress_text(cancel)

        def progress(target, result):  # On a worker thread.
            if result is not None: self.app.call_soon(lambda: self.progressed(cancel, target, result))

        def task():  # Never raises, as query_page's own.
            try: return alerts.read(session, clients, seconds, cancel, progress), None
            except Exception as error: return None, error

        def done(answer):
            results, error = answer
            page.cancel = None
            if self.app.session is not session: self.clear(); page.update(); return
            if error is not None:
                self.clear(); page.render_clients(); page.sync()
                self.empty.show("The alerts couldn't be read. " + str(error), page.sign_in_action(error) or ("Try again", self.load)); return
            self.states, self.ran["stamp"], self.ran["cancelled"] = results, datetime.now(), cancel.is_set()
            self.found = alerts.group(results)
            self.chosen = next((alert for alert in self.found if alert["title"] == title), None)
            self.show_summary(); self.render(); self.choose(); page.sync()
        self.app.work(f"Reading the alerts of {plural(len(self.asking), 'client')}…", task, done, page="query")
        page.sync()

    def progressed(self, cancel, target, result):
        if self.page.cancel is not cancel: return  # A late message from a read that ended.
        self.states[target] = result
        self.page.show_state(target); self.progress_text(cancel)
        if self.redraw is None: self.redraw = self.app.root.after(REDRAW_MS, lambda: self.redraw_now(cancel))

    def redraw_now(self, cancel):
        self.redraw = None
        if self.page.cancel is not cancel: return
        self.found = alerts.group(self.states)
        self.chosen = next((alert for alert in self.found if self.chosen and alert["title"] == self.chosen["title"]), self.chosen)
        self.render()

    def progress_text(self, cancel):
        text = "Cancelling…" if cancel.is_set() else f"{len(self.states)} of {plural(len(self.asking), 'client')} answered…"
        HuntView.put(self.summary, text); self.app.status.set("Reading alerts: " + text)

    def show_summary(self):
        kinds = [result["kind"] for result in self.states.values()]
        failed = sum(kinds.count(kind) for kind in (fleet.FAILED, fleet.CANCELLED))
        total = sum(alert["alerts"] for alert in self.found)
        parts = [f"{plural(total, 'alert').replace(str(total), f'{total:,}', 1)} at {kinds.count(hunts.HITS)} of {plural(len(kinds), 'client')}"]
        for count, words in ((kinds.count(hunts.CLEAN), "with none"), (kinds.count(hunts.NO_DATA), "sending no alerts"),
                             (kinds.count(hunts.UNSURE), "not sure"), (failed, "not read"), (kinds.count(fleet.SKIPPED), "not asked"),
                             (sum(result["more"] for result in self.states.values()), "cut off")):
            if count: parts.append(f"{count} {words}")
        parts += [last_period(self.ran["seconds"]), f"read {self.ran['stamp']:%H:%M}"]
        HuntView.put(self.summary, "  ·  ".join(parts))
        self.app.flash(("Cancelled: " if self.ran["cancelled"] else "Alerts read: ") + parts[0] + ".",
                       "warning" if self.ran["cancelled"] or failed else "success")

    # ------------------------------------------------------------- the list
    def shown(self):
        term, only = self.search.get().strip().casefold(), self.filter.get()
        found = [alert for alert in self.found if (only != "several" or len(alert["clients"]) > 1) and (only != "high" or alert["severity"] == 3)
                 and (not term or term in " ".join([alert["title"], *alert["products"], *alert["user"], *alert["clients"]]).casefold())]
        if self.tree.sort_state:
            key, descending = self.tree.sort_state
            value = dict(title=lambda alert: alert["title"].casefold(), severity=lambda alert: alert["severity"], alerts=lambda alert: alert["alerts"],
                         clients=lambda alert: len(alert["clients"]), last=lambda alert: alert["last"].timestamp() if alert["last"] else 0)[key]
            found.sort(key=value, reverse=descending)
        return found

    def render(self):
        self.filtering.cancel()
        for value, label in FILTERS:
            count = sum(value == "all" or (len(alert["clients"]) > 1 if value == "several" else alert["severity"] == 3) for alert in self.found)
            self.filters.set_label(value, f"{label} ({count})" if self.found else label)
        self.filters.render()
        top = self.tree.yview()[0]
        self.tree.delete(*self.tree.get_children()); self.rows, today = {}, datetime.now().date()
        for index, alert in enumerate(self.shown()):
            item = str(index); self.rows[item] = alert
            self.tree.insert("", "end", iid=item, image=kit.dot(TONES[alert["severity"]], self.tree), values=(
                alert["title"], alerts.SEVERITIES[alert["severity"]], len(alert["clients"]), f"{alert['alerts']:,}", when(alert["last"], today)))
            if alert is self.chosen: self.tree.selection_set(item); self.tree.focus(item)
        self.tree.yview_moveto(top)
        if self.rows: self.empty.hide()
        elif self.found: self.empty.show("No alert matches.", ("Show all", lambda: (self.search.set(""), self.filter.set("all"))))
        elif self.ran and self.ran["stamp"]:
            self.empty.show(f"No alerts in {last_period(self.ran['seconds'])} from the clients that answered.")

    def select(self):
        alert = self.rows.get(next(iter(self.tree.selection()), None))
        if alert is None or alert is self.chosen: return
        self.chosen, self.picked = alert, False
        if not self.page.running(): self.choose()  # While answers arrive, once they are all in.

    def choose(self):
        """Tick the clients that have the alert, and offer the hunt made for it."""
        if self.chosen:
            page = self.page
            page.selected = {target for target in self.chosen["clients"] if target in page.targets and page.selectable(target)}
            page.search.set("")
            suggested = None if self.picked else alerts.suggest(self.hunts, self.chosen)
            if suggested: self.hunt_name.set(suggested["title"])
        self.describe(); self.page.render_clients(); self.page.clients.yview_moveto(0); self.page.sync()

    def pick_hunt(self):
        self.picked = True; self.hunt_box.selection_clear(); self.describe(); self.page.sync()

    @staticmethod
    def some(values):
        return ", ".join(values[:NAMED]) + (f" and {len(values) - NAMED} more" if len(values) > NAMED else "")

    def describe(self):
        """The alert selected in words, and what of it the hunt gets."""
        alert, hunt = self.chosen, self.hunt()
        self.heading.configure(text=alert["title"] if alert else CHOOSE); self.heading.tooltip_text = alert["title"] if alert else ""
        if not alert: HuntView.put(self.about, ""); HuntView.put(self.fills, ""); return
        HuntView.put(self.about, "  ·  ".join(filter(None, (
            f"{plural(alert['alerts'], 'alert')} at {plural(len(alert['clients']), 'client')}: {self.some(sorted(alert['clients'], key=str.casefold))}",
            ", ".join(alert["products"])))))
        if not hunt: HuntView.put(self.fills, ""); return
        typed = alerts.fill(hunt, alert)
        parts = [f"{spec['label']}: {self.some(typed[key].split(', ')) if spec['type'].endswith('_list') else typed[key]}"
                 for key, spec in hunt["inputs"].items() if key in typed]
        missing = [spec["label"] for key, spec in hunt["inputs"].items() if spec["required"] and key not in typed]
        text = "Fills in " + "  ·  ".join(parts) if parts else "" if missing else "The alert names nothing this hunt takes, so it looks at everything." \
            if any(query["always"] or not query["uses"] for query in hunt["queries"]) else "The alert names nothing this hunt takes. You'll be asked."
        if missing: text = (text + "  ·  " if text else "") + f"You'll be asked for {', '.join(missing)}."
        if alert["unnamed"] and any(spec["type"].startswith("user") for spec in hunt["inputs"].values()):
            text += f"  ·  Left out, no full sign-in name: {self.some(alert['unnamed'])}"
        HuntView.put(self.fills, text)

    def menu(self, item):
        """Right-click: the rule behind the alert, or straight to a hunt."""
        ready = not self.app.busy and self.chosen is not None
        ours = bool(self.chosen and self.chosen["rules"])
        return [("Edit rule" if ours or not self.chosen else "Edit rule (not raised by a Sentinel rule)", self.edit_rule, ready and ours), None] + [
                ("Run hunt: " + hunt["title"], lambda title=hunt["title"]: (self.hunt_name.set(title), self.pick_hunt(), self.page.run()), ready)
                for hunt in self.hunts]

    def edit_rule(self):
        """Open the rule that raised the alert in the Rule builder: the library's file when it has the rule, else the
        client's own copy as a new library rule, as Drift's Add to library does. Nothing changes at any client."""
        app, alert = self.app, self.chosen
        if app.busy or not alert or not alert["rules"] or app.session is None: return
        copies, library = alerts.copies(alert, self.page.selected), app.catalog_page
        rules = {str(rule.get("id", "")).lower(): rule for rule in (library.snapshot or {}).get("rules", [])}
        known = next((rule_id for rule_id, _ in copies if rule_id in rules), None)
        others = len({target for rule_id, targets in copies if rule_id not in rules for target in targets})
        if known:
            library.edit(rules[known], "The library's rule behind this alert. Submitting updates it for every client it is assigned to." + (
                f" {plural(others, 'client')} with this alert {'has' if others == 1 else 'have'} a rule of their own, which this doesn't change." if others else ""))
            return
        rule_id, targets = copies[0]
        retired = ((library.snapshot or {}).get("retired") or {}).get(rule_id)
        if retired:
            kit.alert(app.root, "Edit rule", f"“{retired['name'] or alert['title']}” was retired from the rule library, so it can't be edited there. "
                      f"{plural(len(targets), 'client')} still {'runs' if len(targets) == 1 else 'run'} a copy: remove it with Delete retired rules in Drift.",
                      tone="info"); return
        target, session = targets[0], app.session
        workspace = workspace_of(self.page.targets.get(target, {}))
        if workspace is None:
            kit.alert(app.root, "Edit rule", f"The rule isn't in the rule library, and {target}'s file doesn't say where its workspace is, "
                      "so the rule can't be read there. Edit it in that client's Sentinel.", tone="info"); return

        def task():
            record = read_client_rule(session, workspace, rule_id, rule_schema.API_VERSION)
            try: return live_rules.convert(record)
            except live_rules.NotConvertible as error: return dict(refused=str(error))

        def done(result):
            if app.session is not session: return
            if result.get("refused"):
                kit.alert(app.root, "Edit rule", f"“{alert['title']}” can't be edited from here. " + result["refused"], tone="warning"); return
            name = result["rule"]["name"]
            twin = next((rule for rule in rules.values() if str(rule.get("name", "")).strip().casefold() == name.strip().casefold()), None)
            others = len(alert["clients"]) - len(targets)
            note = " ".join(filter(None, (
                f"Read from {target}: this rule isn't in the library, so submitting adds it as a new one." if library.snapshot else
                f"Read from {target}. The rule library isn't loaded, so check that it doesn't have this rule before you submit.",
                f"The library has another rule with this name ({twin['path']}): edit that one instead if they are meant to be the same." if twin else "",
                f"{plural(others, 'other client')} with this alert {'has' if others == 1 else 'have'} another copy. To open one of those, tick only that client first."
                if others > 0 else "", *result["notes"], "Before you submit: " + " ".join(result["fixes"]) if result["fixes"] else "")))
            if app.rule_builder.edit_rule(result["rule"], source=None, note=note): app.show_page("builder")
        app.work(f"Reading the rule from {target}…", task, done, page="query", failed="Couldn't read the rule from Sentinel")

    def run_hunt(self):
        """The hunt chosen, on the ticked clients, with what the alert names. It shows on the Hunt side."""
        alert, hunt = self.chosen, self.hunt()
        if alert and hunt: self.page.hunt.start(hunt, alerts.fill(hunt, alert), self.ran["seconds"])

    # ------------------------------------------------------------- the client list
    def client_status(self, target):
        """(text, tag) for the client list: this client's part in the alert selected, else how it answered."""
        result = self.states.get(target)
        if not isinstance(result, dict): return ("Waiting", "") if target in self.asking and self.page.running() else None
        if result["kind"] == hunts.HITS:
            if self.chosen and not self.page.running():
                count = self.chosen["clients"].get(target)
                return (plural(count, "alert"), "") if count else ("", "")
            return plural(sum(int(row[result["columns"].index("Alerts")] or 0) for row in result["rows"]), "alert"), ""
        if result["kind"] == hunts.CLEAN: return "No alerts", "muted"
        if result["kind"] == hunts.NO_DATA: return "Sends no alerts", "muted"
        return result["label"], "danger" if result["kind"] == fleet.FAILED else "muted"

    def details(self, target):
        result = self.states.get(target)
        if not isinstance(result, dict) or result["kind"] in (hunts.HITS, hunts.CLEAN): return None
        return result["label"], result["message"], result["raw"]

    def order(self, target):
        """The clients that have the alert selected come first."""
        return 0 if self.chosen and target in self.chosen["clients"] else 1
