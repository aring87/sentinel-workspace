"""Rule tuning: run a rule's KQL against many clients at once and see how many alerts it would have raised in each,
before anything is deployed. One sign-in in the managing tenant reaches every client through Azure Lighthouse.

rule_tuning finds the workspaces, replays the rule's schedule and counts the alerts; this page is its form and its
results. Everything is read-only. A test's results stay while the rule is changed: the threshold, alert grouping and
pause are applied to the counts already read, so their effect shows at once; a change to the query, schedule or test
period marks the results out of date until the next run. Keep as Before sets a run aside to compare with."""
from datetime import datetime
from pathlib import Path
import threading
import tkinter as tk
from tkinter import filedialog, ttk

from . import kql_check
from . import kql_parser
from . import query_runner as runner
from . import rule_drafts as drafts
from . import rule_schema
from . import rule_tuning as tuning
from . import ui_kit as kit
from .assignment_dialog import ClientPicker
from .auth_recovery import AuthenticationRequired
from .desktop_backend import Stop
from .desktop_theme import COLORS, FONTS, KQL_THEMES, TONES, px
from .gov_onboarding import GOV_CLOUD
from .kql_editor import KqlEditor, fix_label
from .repository_catalog import parse_yaml
from .rule_builder_page import (KQL_DELAY, OPERATORS, UNITS, column_widths, elapsed_text, join_duration, plural,
                                seconds_or_none, split_duration)

PERIODS = (("1", "1 day"), ("3", "3"), ("7", "7"), ("14", "14"), ("30", "30 days"))
QUERY_LINES = 8
COLUMNS = (("name", "Client", 190, True), ("workspace", "Workspace", 150, True), ("alerts", "Alerts", 64, False),
           ("per_day", "Per day", 70, False), ("before", "Before", 68, False), ("change", "Change", 72, False),
           ("runs", "Alerted runs", 104, False), ("peak", "Peak", 60, False), ("status", "Status", 170, True))
WAITING = "Not run"


def local(moment):
    return moment.astimezone().strftime("%d %b %Y %H:%M")


def signed(number):
    return f"{number:+,}" if number else "0"


class TuningPage(ClientPicker):
    def __init__(self, app, parent):
        self.app = app
        self.session = None          # The sign-in the client list and the results came from.
        self.tried = None            # The sign-in whose clients were looked for (so a failure isn't retried forever).
        self.found = []              # rule_tuning.find_clients.
        self.selected, self.visible, self.locked = set(), {}, False  # ClientPicker: workspace IDs.
        self.results, self.tested = {}, None  # Workspace ID -> result; (query, frequency, look back, days) they are for.
        self.before = {}             # Workspace ID -> alerts kept from an earlier run.
        self.cancel = None           # Set while a test runs.
        self.source = None           # The Rule builder rule on show: its ID and the settings it came with.
        self.kql_job = None
        self.vars = {key: tk.StringVar(value=value) for key, value in dict(
            frequency="PT1H", lookback="PT1H", operator="GreaterThan", threshold="0", grouping="SingleAlert",
            pause="PT0H", days="7").items()}
        self.build_rule(parent)
        self.build_clients(parent)
        self.build_detail(parent)
        for key, var in self.vars.items(): var.trace_add("write", lambda *args: self.changed_rule())
        parent.bind("<Destroy>", lambda event: self.cancel and self.cancel.set(), add="+")  # Closing mid-test stops it.
        self.check_kql(); self.render()

    # ------------------------------------------------------------ the rule
    def build_rule(self, parent):
        card = kit.Card(parent, "Rule", "The query, its schedule and what counts as an alert. Nothing here is saved or deployed.")
        card.frame.pack(fill="x", pady=(0, kit.space("lg")))
        self.send_button = ttk.Button(card.actions, text="Send to Rule builder", style="Small.Secondary.TButton",
                                      command=self.send_to_builder)
        self.send_button.pack(side="right")
        kit.tooltip(self.send_button, "Put this query, schedule and threshold in the Rule builder")
        self.take_button = ttk.Button(card.actions, text="Use the Rule builder's rule", style="Small.Secondary.TButton",
                                      command=self.take_from_builder)
        self.take_button.pack(side="right", padx=(0, px(8)))
        kit.tooltip(self.take_button, "Copy the rule open in the Rule builder here. To tune a library rule, open it there first "
                                      "with Edit existing rule…")
        body = card.body
        kit.field_label(body, "Query (KQL)", "Log Analytics reads and runs it in each client's own workspace")
        frame, self.text = kit.text_area(body, QUERY_LINES, undo=True, placeholder=(
            'SigninLogs\n| where ResultType != "0"\n| summarize Attempts = count() by UserPrincipalName'))
        frame.pack(fill="x", pady=(0, px(4)))
        self.app.inputs.append(self.text)
        self.editor = KqlEditor(self.text, self.app.ui_state.get("kql_theme"))
        self.editor.changed = self.check_kql
        self.text.bind("<<Modified>>", lambda event: self.text_changed(), add="+")
        self.text.bind("<Shift-Return>", lambda event: self.run() or "break")
        row = tk.Frame(body, bg=COLORS["card"], bd=0); row.pack(fill="x", pady=(0, px(10)))
        row.columnconfigure(0, weight=1)
        self.kql_line = tk.Label(row, text="", font=FONTS["small"], fg=COLORS["muted"], bg=COLORS["card"], justify="left",
                                 anchor="w", bd=0, width=1)
        self.kql_line.grid(row=0, column=0, sticky="new"); kit.wrap_to_parent(self.kql_line, minimum=px(160))
        self.kql_fix = kit.link(row, "", self.fix_kql, COLORS["accent"], COLORS["accent_hover"], COLORS["card"])
        kit.tooltip(self.kql_fix, "Puts in the spelling the check suggests. Ctrl+Z undoes it.")

        fields = ttk.Frame(body, style="Card.TFrame"); fields.pack(fill="x")
        fields.columnconfigure((0, 1, 2), weight=1, uniform="fields")
        def column(index, line=0):
            frame = ttk.Frame(fields, style="Card.TFrame")
            frame.grid(row=line, column=index, sticky="new", padx=(0, px(12)) if index < 2 else 0, pady=(0, px(12)))
            return frame
        self.duration(column(0), "Run every", "frequency")
        self.duration(column(1), "Look back", "lookback")
        limit = column(2); kit.field_label(limit, "Alert when the number of results")
        pair = ttk.Frame(limit, style="Card.TFrame"); pair.pack(fill="x")
        self.combo(pair, "operator", OPERATORS).pack(side="left", fill="x", expand=True)
        spin = ttk.Spinbox(pair, textvariable=self.vars["threshold"], from_=0, to=1000000, width=8)
        spin.pack(side="left", padx=(px(8), 0)); self.app.inputs.append(spin)
        each = column(0, 1); kit.field_label(each, "Each run raises")
        self.combo(each, "grouping", (("SingleAlert", "One alert for all its results"),
                                      ("AlertPerResult", "One alert for each result"))).pack(fill="x")
        self.duration(column(1, 1), "Pause after an alert", "pause", hint="0 for no pause", lowest=0)
        period = column(2, 1); kit.field_label(period, "Test period")
        kit.Segmented(period, self.vars["days"], PERIODS, lambda: not self.running(), compact=True).pack(anchor="w")
        self.note = tk.StringVar()
        self.note_label = kit.wrap_to_parent(ttk.Label(body, textvariable=self.note, style="Hint.TLabel", justify="left", width=1))

    def combo(self, parent, key, pairs):
        """A drop-down of (value, shown text) for vars[key]."""
        var, shown = self.vars[key], tk.StringVar()
        texts, values = dict(pairs), {text: value for value, text in pairs}
        box = ttk.Combobox(parent, textvariable=shown, values=list(values), state="readonly", width=16)
        box.shown = shown; box.bind("<MouseWheel>", lambda event: "break")
        shown.trace_add("write", lambda *args: var.get() != values[shown.get()] and var.set(values[shown.get()]))
        def show(*args):
            if var.get() in texts and shown.get() != texts[var.get()]: shown.set(texts[var.get()])
        var.trace_add("write", show); show()
        self.app.inputs.append(box)
        return box

    def duration(self, parent, label, key, hint=None, lowest=1):
        """A number and its unit for vars[key], kept as an ISO 8601 duration."""
        kit.field_label(parent, label, hint)
        var, amount, unit = self.vars[key], tk.StringVar(), tk.StringVar()
        row = ttk.Frame(parent, style="Card.TFrame"); row.pack(fill="x")
        spin = ttk.Spinbox(row, textvariable=amount, from_=lowest, to=20160, width=6)
        spin.pack(side="left", fill="x", expand=True)
        units = ttk.Combobox(row, textvariable=unit, values=[name for name, _ in UNITS], state="readonly", width=9)
        units.pack(side="left", padx=(px(8), 0)); units.bind("<MouseWheel>", lambda event: "break")
        self.app.inputs.extend((spin, units))
        guard = [False]
        def shared(change):
            def run(*args):
                if guard[0]: return
                guard[0] = True
                try: change()
                finally: guard[0] = False
            return run
        def show():
            zero = var.get() in ("PT0M", "PT0H", "P0D")
            number, name = ("0", "hours") if zero else split_duration(var.get())
            amount.set(number); unit.set(name)
        compose = shared(lambda: var.set(join_duration(amount.get(), unit.get())))
        amount.trace_add("write", compose); unit.trace_add("write", compose)
        var.trace_add("write", shared(show)); shared(show)()

    def text_changed(self):
        if not self.text.edit_modified(): return
        self.text.edit_modified(False)
        self.editor.paint()
        if self.kql_job is not None: self.app.root.after_cancel(self.kql_job)
        self.kql_job = self.app.root.after(KQL_DELAY, self.check_kql)
        self.changed_rule()

    def check_kql(self):
        """The offline check as the query is typed (kql_check and kql_parser). Log Analytics reads the query in full at each run."""
        if self.kql_job is not None: self.app.root.after_cancel(self.kql_job)
        self.kql_job = None
        report = self.editor.check()
        line, tone = kql_check.summary(report) if report else (
            "Type or paste a rule's query, or bring one from the Rule builder.", "neutral")
        self.kql_line.configure(text=line, fg=COLORS["muted"] if tone == "neutral" else TONES[tone][0])
        fixes = self.editor.fixes()
        self.kql_fix.configure(text=fix_label(fixes))
        if fixes: self.kql_fix.grid(row=0, column=1, sticky="ne", padx=(px(12), 0))
        else: self.kql_fix.grid_remove()

    def fix_kql(self):
        if self.editor.apply(self.editor.fixes()): self.text.focus_set()

    def query(self):
        return self.text.get("1.0", "end-1c")

    def set_query(self, query):
        self.text.delete("1.0", "end"); self.text.insert("1.0", query)
        self.text.edit_modified(False); self.text.edit_reset(); kit.refresh_placeholder(self.text)
        self.check_kql()

    def take_from_builder(self):
        """Copy the Rule builder's rule here, with the alert settings kept in its additional properties."""
        if self.running(): return
        form = self.app.rule_builder.form()
        if not form["query"].strip():
            self.app.flash("The rule in the Rule builder has no query yet.", "warning"); return
        try: extra = parse_yaml(form["advanced"].encode("utf-8")) or {}
        except (ValueError, OSError): extra = {}
        near = form["kind"] == "NRT"
        suppressed = extra.get("suppressionEnabled") is True
        settings = dict(frequency="PT5M" if near else form["queryFrequency"], lookback="PT5M" if near else form["queryPeriod"],
                        operator="GreaterThan" if near else form["triggerOperator"],
                        threshold="0" if near else form["triggerThreshold"],
                        grouping=(extra.get("eventGroupingSettings") or {}).get("aggregationKind") or "SingleAlert",
                        pause=str(extra.get("suppressionDuration", "PT1H")) if suppressed else "PT0H")
        for key, value in settings.items(): self.vars[key].set(value)
        self.set_query(form["query"])
        self.results, self.tested, self.before = {}, None, {}  # Another rule's numbers don't apply.
        self.source = dict(id=form["id"], near=near, grouping=settings["grouping"], pause=settings["pause"])
        notes = [f"From the Rule builder: {form['name'].strip() or 'untitled rule'}."]
        if near: notes.append("Near real-time rules run every minute; this test runs it every 5 minutes, so it may count fewer alerts.")
        grouped = ((extra.get("incidentConfiguration") or {}).get("groupingConfiguration") or extra.get("groupingConfiguration") or {})
        if form["createIncident"] is False: notes.append("It doesn't create incidents, so its alerts open no tickets.")
        elif grouped.get("enabled"): notes.append("It groups alerts into incidents, so there may be fewer tickets than alerts.")
        self.say_rule(" ".join(notes))
        self.render()

    def say_rule(self, text):
        self.note.set(text)
        if text and not self.note_label.winfo_manager(): self.note_label.pack(fill="x")
        elif not text: self.note_label.pack_forget()

    def send_to_builder(self):
        """Put the tuned query, schedule and threshold in the Rule builder: in the rule they came from while it is
        still open there, else in a new rule."""
        if self.app.busy or not self.query().strip(): return
        builder, source = self.app.rule_builder, self.source or {}
        same = source.get("id") == builder.vars["id"].get()
        if not same:
            if not builder.can_discard(): return
            builder.load_form(drafts.new_form()); source = {}
        text = builder.texts["query"]
        text.delete("1.0", "end"); text.insert("1.0", self.query())
        if not source.get("near"):
            for key, mine in (("queryFrequency", "frequency"), ("queryPeriod", "lookback"), ("triggerOperator", "operator"),
                              ("triggerThreshold", "threshold")): builder.vars[key].set(self.vars[mine].get())
        self.source = dict(source, id=builder.vars["id"].get())
        builder.steps.select(1); self.app.show_page("builder")
        other = (self.vars["grouping"].get() != source.get("grouping", "SingleAlert")
                 or self.vars["pause"].get() != source.get("pause", "PT0H"))
        self.app.flash("Sent to the Rule builder." + (" Set alert grouping and suppression there, under Advanced." if other else ""),
                       "warning" if other else "success", 10 if other else 5)

    # ------------------------------------------------------------ clients and results
    def build_clients(self, parent):
        card = self.card = kit.Card(parent, "Clients", "")
        card.frame.pack(fill="x", pady=(0, kit.space("lg")))
        self.summary = card.subtitle_var
        self.run_button = ttk.Button(card.actions, text="Run test", style="Primary.TButton", command=self.run)
        self.run_button.pack(side="right"); kit.tooltip(self.run_button, "")
        self.stop_button = ttk.Button(card.actions, text="Stop", style="Secondary.TButton", command=self.stop)
        self.keep_button = ttk.Button(card.actions, text="Keep as Before", style="Secondary.TButton", command=self.keep)
        self.keep_button.pack(side="right", padx=(0, px(8)))
        kit.tooltip(self.keep_button, "Set these alert counts aside, then change the rule and run again to compare")
        self.save_button = ttk.Button(card.actions, text="Save CSV…", style="Secondary.TButton", command=self.save)
        self.save_button.pack(side="right", padx=(0, px(8)))
        self.message = tk.StringVar()
        self.banner = kit.Banner(card.body, self.message, tone="danger")  # Packed for a problem.
        self.table_frame, self.clients, self.empty = kit.table(card.body, COLUMNS, height=8, sort=True, check=True)
        self.table_frame.pack(fill="x")
        for key, least in (("name", 130), ("workspace", 80), ("status", 90)):  # Names give way last in a narrow window.
            self.clients.column(key, minwidth=px(least))
        self.pickable()
        self.clients.bind("<<TreeviewSelect>>", lambda event: (self.show_detail(), self.sync()), add="+")
        foot = ttk.Frame(card.body, style="Card.TFrame"); foot.pack(fill="x", pady=(px(8), 0))
        self.refresh_button = ttk.Button(foot, text="Refresh clients", style="Small.Secondary.TButton", command=self.load_clients)
        self.refresh_button.pack(side="left")
        kit.tooltip(self.refresh_button, "Find every workspace your sign-in reaches again")
        self.count = tk.StringVar()
        kit.wrap_to_parent(ttk.Label(foot, textvariable=self.count, style="Hint.TLabel", justify="left", width=1),
                           minimum=px(160)).pack(side="left", fill="x", expand=True, padx=(px(12), 0))

    def build_detail(self, parent):
        card = self.detail = kit.Card(parent, "Results", "")
        self.detail_text = card.subtitle_var
        self.runs = ttk.Combobox(card.actions, values=[], state="readonly", width=32)
        self.runs.bind("<MouseWheel>", lambda event: "break")
        self.show_button = ttk.Button(card.actions, text="Show results", style="Secondary.TButton", command=self.show_rows)
        self.show_button.pack(side="right"); self.runs.pack(side="right", padx=(0, px(8)))
        kit.tooltip(self.show_button, f"Read what the query returned in that run (up to {tuning.SAMPLE_ROWS} rows)")
        self.rows_frame, self.rows_tree, self.shown_for = None, None, None
        self.rows_text = tk.StringVar()
        self.rows_label = ttk.Label(card.body, textvariable=self.rows_text, style="Hint.TLabel")

    # ClientPicker's hooks: rows are workspace IDs.
    def can_pick(self):
        return not self.app.busy

    def invalidate(self):
        self.sync()

    def count_text(self):
        """How big the test is, or why it can't run."""
        if not self.found: return ""
        chosen = f"{len(self.selected)} of {plural(len(self.found), 'client')} ticked"
        try: windows = self.windows()
        except Stop as error: return chosen + ". " + str(error)
        total = len(windows) * len(self.selected)
        if not total: return chosen + "."
        text = f"{chosen}  ·  {plural(len(windows), 'run')} each, {total:,} queries"
        if total > tuning.MAX_QUERIES:
            return text + f". One test runs at most {tuning.MAX_QUERIES:,}: choose a shorter test period or fewer clients."
        least = total / tuning.RATE * tuning.RATE_SECONDS
        return text + (f", at least {elapsed_text(least)} at the rate Log Analytics allows" if total > tuning.RATE else "")

    def windows(self):
        frequency, lookback = (seconds_or_none(self.vars[key].get()) for key in ("frequency", "lookback"))
        if frequency is None or lookback is None: raise Stop("Enter whole numbers for Run every and Look back.")
        return tuning.schedule(int(self.vars["days"].get()) * 86400, frequency, lookback, tuning.now())

    def inputs(self):
        """What the results depend on; the threshold, grouping and pause are applied to them afterwards."""
        return (self.query().strip(), self.vars["frequency"].get(), self.vars["lookback"].get(), self.vars["days"].get())

    def running(self):
        return self.cancel is not None

    def opened(self):
        """The page was chosen: read the saved rule library (it names the clients), then find the clients."""
        library = self.app.catalog_page
        if library.snapshot is None and not library.error.get() and not library.loading and not self.app.busy:
            library.auto_load()
        self.update()

    def update(self):
        """The sign-in or the rule library changed."""
        if self.app.session is not self.session:
            self.session, self.tried = self.app.session, None
            self.found, self.selected, self.results, self.tested, self.before = [], set(), {}, None, {}
        names = tuning.library_names(self.app.catalog_page.snapshot)
        for client in self.found: client["name"] = names.get(client["workspace_id"], client["name"])
        self.render()

    def blocker(self):
        app = self.app
        if app.session is None or not app.signed_in():
            return ("Sign in with your account in the managing tenant: Azure Lighthouse reaches every client from there.",
                    ("Go to Connect", lambda: app.show_page("connect")), False)
        if getattr(app.session, "cloud", None) == GOV_CLOUD:
            return ("Rule tuning isn't available for Azure Government (GCC High) yet.", None, False)
        if app.busy and not self.found: return ("Finding the clients your sign-in reaches…", None, True)
        if not self.found:
            return ("No Log Analytics workspaces found with this sign-in." if self.tried is app.session else
                    "Find the clients your sign-in reaches.", ("Find clients", self.load_clients), False)
        return None

    def load_clients(self):
        app = self.app
        if app.busy or not app.signed_in() or getattr(app.session, "cloud", None) == GOV_CLOUD: return
        session = self.tried = app.session
        subscriptions, snapshot = list(app.subscriptions), app.catalog_page.snapshot
        def task():
            return tuning.find_clients(session, subscriptions or session.refresh_subscriptions(), snapshot)
        def done(found):
            if app.session is not session: return
            known = {client["workspace_id"] for client in self.found}
            self.found = found
            here = {client["workspace_id"] for client in found}
            fresh = {client["workspace_id"] for client in found if client["sentinel"] and client["workspace_id"] not in known}
            self.selected = (self.selected & here) | fresh
            self.render()
        app.work("Finding the clients your sign-in reaches…", task, done, page="tuning", failed="Couldn't find your clients")

    # ------------------------------------------------------------ run
    def problem(self):
        """Why a test can't start now, or None."""
        if self.blocker(): return self.blocker()[0]
        if not self.query().strip(): return "Type or paste the rule's query first."
        errors = kql_parser.check(self.query()).errors
        if errors: return "Fix the query first. " + str(errors[0])
        if not self.selected: return "Tick at least one client."
        try: total = len(self.windows()) * len(self.selected)
        except Stop as error: return str(error)
        if total > tuning.MAX_QUERIES: return "The test is too big. Choose a shorter test period or fewer clients."
        return None

    def run(self):
        if self.app.busy: return
        problem = self.problem()
        if problem: self.say(problem, "warning"); return
        self.say("")
        session, query, inputs, windows = self.app.session, self.query(), self.inputs(), self.windows()
        clients = [client for client in self.found if client["workspace_id"] in self.selected]
        cancel = self.cancel = threading.Event()
        self.results, self.tested = {}, inputs
        logs = tuning.LogAnalytics(session, cancel)
        soon = self.app.call_soon
        reported = [0]
        def progress(done, total):
            if done == total or done - reported[0] >= max(1, total // 100):
                reported[0] = done
                soon(lambda: cancel is self.cancel and self.app.status.set(f"Testing the rule: {done:,} of {total:,} queries…"))
        def finished(result):
            soon(lambda: cancel is self.cancel and self.add(result))
        def task():
            try: return tuning.test_rule(logs, clients, query, windows, progress, finished), None
            except AuthenticationRequired: self.cancel = None; raise  # The app offers a fresh sign-in.
            except Stop as error: return [], error
            except BaseException: self.cancel = None; raise
        def done(outcome):
            results, error = outcome
            self.cancel = None
            if self.app.session is not session: self.update(); return
            if error is not None: self.tested = None; self.failed(error)
            for result in results: self.results[result["client"]["workspace_id"]] = result
            self.render()
            if error is None:
                if cancel.is_set(): self.app.flash("Test stopped. The runs that finished are shown.", "warning")
                else: self.app.flash("Test finished: " + self.totals()[0] + ".")
        self.app.work("Testing the rule…", task, done, page="tuning", failed="Couldn't test the rule")
        self.render()

    def add(self, result):
        self.results[result["client"]["workspace_id"]] = result
        self.render()

    def stop(self):
        if self.cancel is not None:
            self.cancel.set(); self.stop_button.configure(state="disabled"); self.app.status.set("Stopping…")

    def say(self, text, tone="danger"):
        self.message.set(text); self.banner.tone(tone)
        if text and not self.banner.winfo_manager(): self.banner.pack(fill="x", pady=(0, px(10)), before=self.table_frame)
        elif not text: self.banner.pack_forget()

    def failed(self, error):
        """Log Analytics couldn't read the query: say why and mark the place in it."""
        detail = getattr(error, "detail", None)
        self.say("Log Analytics couldn't read the query: " + detail if detail else str(error))
        place = tuning.error_place(detail)
        if place:
            start = f"{place[0]}.{place[1]}"
            self.text.tag_add("kql-error", start, f"{start} wordend")
            self.text.see(start)

    # ------------------------------------------------------------ show
    def alert_settings(self):
        """The settings applied to the counts, or None while one of them isn't a number yet."""
        threshold, pause = self.vars["threshold"].get().strip(), self.vars["pause"].get()
        seconds = 0 if pause in ("PT0M", "PT0H", "P0D") else seconds_or_none(pause)
        if not threshold.isdigit() or seconds is None: return None
        return dict(operator=self.vars["operator"].get(), threshold=int(threshold), suppress=seconds,
                    per_result=self.vars["grouping"].get() == "AlertPerResult")

    def outcome(self, workspace_id):
        """rule_tuning.alerts for a client's results, or None when it has none that could be read."""
        result, settings = self.results.get(workspace_id), self.alert_settings()
        if not result or not settings or all(count is None for _, count in result["runs"]): return None
        return tuning.alerts(result["runs"], **settings)

    def row(self, client):
        key = client["workspace_id"]
        result, outcome, before = self.results.get(key), self.outcome(key), self.before.get(key)
        row = dict(name=client["name"], workspace=client["workspace"], alerts="", per_day="", change="", runs="", peak="",
                   before="" if before is None else before, fired="", ran="",
                   status=result["status"] if result else "Waiting…" if self.running() and key in self.selected else WAITING)
        if outcome:
            # A stopped test covers only part of the period, so its counts are neither a daily rate nor comparable.
            partial = result["status"] == tuning.STOPPED
            row.update(alerts=outcome["alerts"], per_day="" if partial else f"{outcome['alerts'] / int(self.tested[3]):.1f}", peak=outcome["peak"],
                       fired=outcome["fired"], ran=outcome["ran"], runs=f"{outcome['fired']} of {outcome['ran']}",
                       change="" if before is None or partial else signed(outcome["alerts"] - before))
        return row

    def totals(self):
        """('412 alerts across 11 clients…', the same clients' alerts before, or None)."""
        outcomes = {key: outcome for key in self.results if (outcome := self.outcome(key))}
        alerts = sum(outcome["alerts"] for outcome in outcomes.values())
        days = int(self.tested[3]) if self.tested else 1
        text = f"{alerts:,} alert{'' if alerts == 1 else 's'} across {plural(len(outcomes), 'client')} "
        if self.stopped(): return text + "in the runs that finished. The test was stopped before the end.", alerts
        text += "in 24 hours" if days == 1 else f"in {days} days, {alerts / days:,.1f} a day"
        compared = [key for key in outcomes if key in self.before]
        if compared:
            now, then = sum(outcomes[key]["alerts"] for key in compared), sum(self.before[key] for key in compared)
            text += f"  ·  before {then:,} ({signed(now - then)})"
        failed = sum(1 for key, result in self.results.items() if key not in outcomes)
        return text + (f"  ·  {plural(failed, 'client')} couldn't be read" if failed else ""), alerts

    def stopped(self):
        return any(result["status"] == tuning.STOPPED for result in self.results.values())

    def stale(self):
        return bool(self.results) and self.tested is not None and self.tested != self.inputs()

    def changed_rule(self):
        if self.results: self.render()
        else: self.count.set(self.count_text()); self.sync()

    def render(self):
        chosen = self.clients.selection()
        self.clients.delete(*self.clients.get_children())
        self.visible = {}
        for client in self.found:
            key = client["workspace_id"]; self.visible[key] = key
            row = self.row(client)
            self.clients.insert("", "end", iid=key, values=tuple(row[name] for name, *_ in COLUMNS), image=self.box(key),
                                tags=("muted",) if not client["sentinel"] and key not in self.results else ())
        kit.sort_items(self.clients)
        self.clients.selection_set([item for item in chosen if item in self.visible])
        self.paint()
        blocker = self.blocker()
        if blocker: self.empty.show(blocker[0], blocker[1], busy=blocker[2])
        else: self.empty.hide()
        if self.stale(): self.summary.set("Out of date: the query, schedule or test period changed. Run the test again.")
        elif self.results and self.alert_settings() is None: self.summary.set("Enter a whole number for the threshold and the pause.")
        elif self.results: self.summary.set(self.totals()[0])
        else: self.summary.set("Tick the clients to test the rule in. It runs read-only, with your current sign-in.")
        self.show_detail(); self.sync()

    def sync(self):
        app, running = self.app, self.running()
        if app.session is not self.session and not running: self.update(); return
        idle = not app.busy
        problem = self.problem()
        self.run_button.configure(state="normal" if idle and not problem else "disabled")
        self.run_button.tooltip_text = problem or "Replay the rule in the ticked clients (Shift+Enter in the Query box, or F5)"
        if running and not self.stop_button.winfo_manager():
            self.stop_button.configure(state="normal"); self.stop_button.pack(side="right", padx=(0, px(8)), after=self.run_button)
        elif not running: self.stop_button.pack_forget()
        ready = idle and bool(self.results) and not self.stale() and self.alert_settings() is not None
        self.keep_button.configure(state="normal" if ready and not self.stopped() else "disabled")
        self.save_button.configure(state="normal" if ready else "disabled")
        self.refresh_button.configure(state="normal" if idle and app.signed_in() else "disabled")
        self.take_button.configure(state="normal" if idle else "disabled")
        self.send_button.configure(state="normal" if idle and self.query().strip() else "disabled")
        self.show_button.configure(state="normal" if idle and self.runs.cget("values") else "disabled")
        self.paint_theme()
        # The first look for clients, once whatever was running (a sign-in, the rule library) has finished.
        if idle and app.current_page() == "tuning" and app.signed_in() and self.tried is not app.session:
            app.root.after_idle(self.load_clients)

    def paint_theme(self):
        """The Query box follows the theme chosen in the Rule builder."""
        theme = self.app.ui_state.get("kql_theme")
        if theme in KQL_THEMES and theme != self.editor.theme: self.editor.set_theme(theme)

    def keep(self):
        self.before = {key: outcome["alerts"] for key in self.results if (outcome := self.outcome(key))}
        self.render()
        self.app.flash("Kept as Before. Change the rule, then run the test again to compare.")

    def save(self):
        path = filedialog.asksaveasfilename(parent=self.app.root, title="Save the test results",
                                            initialdir=str(Path.home() / "Downloads"),
                                            initialfile=f"rule-tuning-{datetime.now():%Y%m%d-%H%M}.csv",
                                            defaultextension=".csv", filetypes=(("CSV", "*.csv"),))
        if not path: return
        tuning.write_csv(path, [self.row(client) for client in self.found if client["workspace_id"] in self.results])
        self.app.flash("Saved " + Path(path).name + ".")

    # ------------------------------------------------------------ one client's runs
    def show_detail(self):
        """The runs that would have alerted for the client chosen in the table, newest first."""
        chosen = self.clients.selection()
        key = chosen[0] if len(chosen) == 1 else None
        client = next((client for client in self.found if client["workspace_id"] == key), None)
        outcome = self.outcome(key) if client else None
        if not outcome:
            self.detail.frame.pack_forget(); self.runs.configure(values=[]); return
        if not self.detail.frame.winfo_manager(): self.detail.frame.pack(fill="x")
        counts = dict(self.results[key]["runs"])
        self.times = [moment for moment in reversed(outcome["times"])]
        labels = [f"{local(moment)}  ·  {plural(counts[moment], 'result')}" for moment in self.times]
        self.detail.title_var.set(client["name"])
        self.detail_text.set(f"{plural(len(self.times), 'run')} would have alerted. Choose one to see its results."
                             if labels else "No run would have alerted.")
        if tuple(self.runs.cget("values")) != tuple(labels):
            self.runs.configure(values=labels); self.runs.set(labels[0] if labels else "")
        if self.shown_for and (self.shown_for[0] != key or self.stale()): self.clear_rows()

    def clear_rows(self):
        self.shown_for = None; self.rows_label.pack_forget()
        if self.rows_frame is not None: self.rows_frame.destroy(); self.rows_frame = self.rows_tree = None

    def show_rows(self):
        index, chosen = self.runs.current(), self.clients.selection()
        if self.app.busy or index < 0 or len(chosen) != 1 or self.tested is None: return
        key, moment, session = chosen[0], self.times[index], self.app.session
        query, _, lookback, _ = self.tested
        window = (moment - tuning.timedelta(seconds=rule_schema.seconds(lookback)), moment)
        def done(result):
            if self.app.session is not session: return
            self.clear_rows()
            columns, rows = result["columns"], result["rows"]
            self.shown_for = (key, moment)
            self.rows_text.set(f"The run at {local(moment)}: " + (f"first {len(rows)} results" if result["more"] else plural(len(rows), "result")))
            self.rows_label.pack(anchor="w", pady=(0, px(6)))
            if columns:
                self.rows_frame, self.rows_tree, _ = kit.table(self.detail.body, [
                    ("c%d" % number, name, 120, number == len(columns) - 1) for number, name in enumerate(columns)], height=8)
                for number, width in enumerate(column_widths(self.rows_tree, columns, rows)):
                    self.rows_tree.column("c%d" % number, width=width)
                for values in rows: self.rows_tree.insert("", "end", values=values)
                self.rows_frame.pack(fill="x")
            self.app.root.update_idletasks()
            self.app.scroll_into_view(self.detail.frame, only_if_hidden=True)
        self.app.work("Reading that run's results…", lambda: tuning.LogAnalytics(session).rows(key, query, window), done,
                      page="tuning", failed="Couldn't read that run's results")
