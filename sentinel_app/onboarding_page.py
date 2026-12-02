"""Onboarding: add a client's Sentinel workspace to the rule library from the app.

The list is the app's own client list, each marked by whether the rule library already has it. Onboarding one
runs the same Lighthouse onboarding as `python -m sentinel_app.lighthouse_onboarding` (desktop_backend.onboard_run)
with the app's sign-in to that client: a read-only Check first, then Onboard, which registers the Managed Services
provider if needed, deploys the Lighthouse delegation in the client's tenant and opens the client-file pull request
in the detection repository. ISI's own tenant gets the same-tenant path instead (no delegation)."""
import json
import re
import tkinter as tk
from tkinter import ttk
import webbrowser

from . import ui_kit as kit
from .desktop_backend import Stop, config_from_workspace, onboard_run
from .desktop_theme import COLORS, FONTS, px
from .gov_onboarding_dialog import suggested_slug
from .rules_page import CopyValues, Split, detail_pane, link_search

DEFAULT_RULE = "rules/sentinel/baseline/testing/pipeline-connection-test.yml"
# The environment shown, and the workspace label it gives the target: <folder>-workspace-gcc, -workspace-commercial.
ENVIRONMENTS = {"GCC": "workspace-gcc", "Commercial": "workspace-commercial"}
LIST_SUBTITLE = "Your clients, and whether the rule library has each one yet."
DETAIL_SUBTITLE = "Select a client to onboard it."
FILTERS = (("todo", "Not in library"), ("all", "All clients"))
STATUS_TONES = {"In library": "success", "Pull request open": "info", "Delegation created": "warning",
                "Not onboarded": "neutral", "Library not loaded": "neutral"}
PR_LINK = re.compile(r"Review pull request: (https://github\.com/\S+)")
# Azure's answer when the sign-in in use doesn't carry a role yet, typically one just added: a fresh sign-in fixes it.
STALE_ACCESS = re.compile(r"AuthorizationFailed|does not have authorization|refresh your credentials", re.I)
STEP_HINTS = dict(
    signin="Activate your JIT access first. Onboarding needs Owner on the client's subscription, or User Access "
           "Administrator plus Contributor: Activate Contributor on Connect adds Contributor.",
    name="Starts with the connection-test rule, committed disabled, so the client is selectable in the deploy "
         "workflows once its pull request merges.",
    check="Reads the client's tenant and the rule library and lists what Onboard will do. Nothing changes.",
    onboard="Registers the Managed Services provider if needed, creates the Lighthouse delegation in the client's "
            "tenant, and opens the client-file pull request. GitHub review still applies before anything deploys.")


def norm(text):
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", str(text or "").lower())).strip("-")


def base_name(name):
    """The client's name without a trailing -gcc / -commercial: 'Alpine Federal-gcc' -> 'Alpine Federal'."""
    return re.sub(r"\s*-\s*(gcc|commercial)$", "", str(name or "").strip(), flags=re.I)


def suggested_label(name):
    return "workspace-gcc" if str(name or "").strip().lower().endswith("-gcc") else "workspace-commercial"


def suggested_folder(name):
    return suggested_slug(base_name(name))


def library_match(name, snapshot):
    """The library target the app client ``name`` belongs to, or None. A name matches a client folder or a target,
    with or without its -gcc / -commercial suffix (the app's names carry it, the library's folders often don't)."""
    keys = {norm(name), norm(base_name(name)), suggested_folder(name)}
    gcc = suggested_label(name) == "workspace-gcc"
    found = []
    for client in (snapshot or {}).get("clients", []):
        names = {norm(client["name"]), norm(client["target"]), norm(re.sub(r"-workspace(-[a-z]+)?$", "", client["target"]))}
        if keys & names: found.append(client)
    if len(found) > 1:  # A client with two workspaces (3-14): the one whose label matches the name's.
        found = [c for c in found if ("gcc" in c["target"]) == gcc] or found
    return found[0]["target"] if found else None


def stopped_part(error):
    """A stopped run's reason: its text from the last 'STOPPED:' line on (all of it if there is none). The lines
    before it are the run's output, already in Session activity as they were printed."""
    lines = error.split("\n")
    start = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("STOPPED:")), 0)
    return "\n".join(lines[start:]).strip()


def run_state(data, target):
    """The onboarding state a run saved for ``target`` (desktop-data/runs/<target>), or {}."""
    try: return json.loads((data / "runs" / target / "onboarding.state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError): return {}


class OnboardingPage:
    def __init__(self, app, parent, data):
        self.app, self.data = app, data
        self.current = None    # The app client chosen in the list.
        self.reviewed = None   # The config the last successful Check covered.
        self.pull_request = None
        self.reauth = None     # The client being signed in to again from here, until its workspace is back.
        self.shown_key = None  # The connected workspace the details show, to notice a sign-in changing it.
        self.rows = []         # (name, status) for every app client.
        self.split = Split(parent, app.ui_state.get("onboarding_split", 0.42))
        self.split.pack(fill="both", expand=True)
        self.build_list()
        self.build_detail()
        self.build_activity()
        self.update()

    # ------------------------------------------------------------- build
    def build_list(self):
        # The list's pane also holds Session activity, under the list, so the steps keep the full height.
        self.left = tk.Frame(self.split, bg=COLORS["canvas"], bd=0, highlightthickness=0)
        self.split.add(self.left, weight=2)
        card = self.list_card = kit.Card(self.left, "Clients", LIST_SUBTITLE, icon="connect")
        card.frame.pack(fill="both", expand=True)
        self.library_button = ttk.Button(card.actions, text="Refresh library", style="Secondary.TButton",
                                         command=lambda: None if self.app.busy else self.app.catalog_page.load())
        self.library_button.pack(side="right")
        kit.tooltip(self.library_button, "Read the rule library again, for example after an onboarding pull request merges")
        bar = ttk.Frame(card.body, style="Card.TFrame"); bar.pack(fill="x", pady=(0, px(12)))
        bar.columnconfigure(0, weight=1)
        self.search = tk.StringVar()
        self.search_entry = ttk.Entry(bar, textvariable=self.search)
        self.search_entry.grid(row=0, column=0, sticky="ew")
        self.app.inputs.append(self.search_entry)
        kit.placeholder(self.search_entry, self.search, "Search clients  (Ctrl+F)", search=True)
        self.filter = tk.StringVar(value="todo")
        self.filter_bar = kit.Segmented(bar, self.filter, FILTERS, compact=True)
        self.filter_bar.grid(row=0, column=1, padx=(px(10), 0))
        self.table_frame, self.tree, self.empty = kit.table(
            card.body, (("client", "Client", 230, True), ("status", "Status", 150, False)), height=12, sort=True, marker=True)
        self.table_frame.pack(fill="both", expand=True)
        self.render_soon = kit.debounce(self.tree, 150, self.render)
        link_search(self.search_entry, self.tree, self.render_soon)
        self.search.trace_add("write", self.render_soon)
        self.filter.trace_add("write", lambda *args: self.render())
        self.tree.bind("<<TreeviewSelect>>", self.selected)

    def build_detail(self):
        card = self.detail_card = kit.Card(self.split, "Onboard a client", DETAIL_SUBTITLE, icon="shield", tone="neutral")
        self.split.add(card.frame, weight=3)
        self.area, self.detail_empty = detail_pane(card)
        inner = self.area.inner
        self.notice = tk.StringVar()
        self.banner = kit.Banner(inner, self.notice)
        self.pill = kit.Pill(inner, "", "neutral")
        self.steps = ttk.Frame(inner, style="Card.TFrame")
        # 1 Sign in
        self.signin_text = tk.StringVar()
        box = self.step(1, "Sign in to the client", "signin", self.signin_text)
        buttons = ttk.Frame(box, style="Card.TFrame"); buttons.pack(anchor="w", pady=(px(8), 0))
        self.signin_button = ttk.Button(buttons, text="Sign in on Connect", style="Small.Secondary.TButton",
                                        command=self.go_connect)
        self.signin_button.pack(side="left")
        # Signs in to the same client afresh, keeping any Contributor role, so Azure honours a role just added.
        self.again_button = ttk.Button(buttons, text="Sign in again", style="Small.Secondary.TButton",
                                       command=self.sign_in_again)
        kit.tooltip(self.again_button, "Sign in to this client again, keeping any Contributor role you added, so Azure "
                                       "applies a role you just added. Your workspace is selected again afterwards.")
        self.workspace = CopyValues(box, key_width=14, copied=lambda key: self.app.flash(key + " copied."))
        # 2 Client file
        box = self.step(2, "Name its client file", "name")
        row = ttk.Frame(box, style="Card.TFrame"); row.pack(fill="x", pady=(px(8), 0))
        row.columnconfigure((0, 1), weight=1, uniform="onboarding")
        left = ttk.Frame(row, style="Card.TFrame"); left.grid(row=0, column=0, sticky="new", padx=(0, px(12)))
        right = ttk.Frame(row, style="Card.TFrame"); right.grid(row=0, column=1, sticky="new")
        kit.field_label(left, "Client folder", "lowercase, hyphens")
        self.folder = tk.StringVar()
        self.folder_entry = ttk.Entry(left, textvariable=self.folder); self.folder_entry.pack(fill="x")
        kit.field_label(right, "Environment")
        self.environment = tk.StringVar(value="GCC")
        self.label_box = ttk.Combobox(right, textvariable=self.environment, values=list(ENVIRONMENTS), state="readonly")
        self.label_box.pack(fill="x")
        self.path = tk.StringVar()
        ttk.Label(box, textvariable=self.path, style="Value.TLabel").pack(anchor="w", pady=(px(10), 0))
        for variable in (self.folder, self.environment): variable.trace_add("write", lambda *args: self.settings_changed())
        # 3 Check
        box = self.step(3, "Check", "check")
        self.check_button = ttk.Button(box, text="Check", style="Primary.TButton", command=lambda: self.run(False))
        self.check_button.pack(anchor="w", pady=(px(8), px(10)))
        frame, self.plan = kit.text_area(box, 10, readonly=True, placeholder="The plan appears here after Check. "
                                                                             "Nothing changes until you onboard.")
        frame.pack(fill="both", expand=True)
        self.plan.tag_configure("danger", foreground=COLORS["danger"])
        # 4 Onboard
        box = self.step(4, "Onboard", "onboard")
        buttons = ttk.Frame(box, style="Card.TFrame"); buttons.pack(anchor="w", pady=(px(8), 0))
        self.onboard_button = ttk.Button(buttons, text="Onboard client", style="Secondary.TButton",
                                         command=lambda: self.run(True))
        self.onboard_button.pack(side="left")
        self.pr_button = ttk.Button(buttons, text="Open pull request", style="Secondary.TButton", command=self.open_pr)
        self.pr_button.pack(side="left", padx=(px(8), 0))
        self.controls = (self.check_button, self.onboard_button, self.pr_button, self.signin_button, self.again_button)

    def build_activity(self):
        """This page's Session activity, under the client list: each step of a check or onboarding as it runs.
        Packed ahead of the list so a short window shrinks the list rather than the log; made last, so Tab reaches
        it after the steps."""
        card = self.activity_card = kit.Card(self.left, "Session activity", "Each step of a check or onboarding as it "
                                             "runs.", icon="activity", tone="neutral")
        card.frame.pack(side="bottom", fill="x", pady=(kit.space("lg"), 0), before=self.list_card.frame)
        clear = ttk.Button(card.actions, text="Clear", style="Small.Ghost.TButton",
                           command=lambda: kit.set_text(self.logbox, ""))
        clear.pack(); kit.tooltip(clear, "Clear the onboarding activity log")
        frame, self.logbox = kit.text_area(card.body, 6, readonly=True, placeholder="Each Azure and GitHub step of a "
                                           "check or onboarding appears here as it runs, with any errors.")
        frame.pack(fill="both", expand=True)
        self.logbox.tag_configure("stamp", foreground=COLORS["muted"])
        self.app.logboxes["onboarding"] = self.logbox

    def step(self, number, title, hint, text=None):
        """A numbered step: its heading, an optional status line and its hint. Returns the step's frame."""
        box = ttk.Frame(self.steps, style="Card.TFrame"); box.pack(fill="x", pady=(0, px(20)))
        head = ttk.Frame(box, style="Card.TFrame"); head.pack(fill="x")
        # The step's number in a soft accent square, as card headers mark their icon.
        tk.Label(head, text=str(number), font=FONTS["strong_small"], bg=COLORS["accent_soft"], fg=COLORS["accent"],
                 width=2, bd=0).pack(side="left", padx=(0, px(10)))
        ttk.Label(head, text=title, style="Strong.TLabel").pack(side="left")
        if text is not None:
            kit.wrap_to_parent(ttk.Label(box, textvariable=text, style="Body.TLabel", justify="left", width=1),
                               minimum=px(160)).pack(fill="x", pady=(px(6), 0))
        kit.wrap_to_parent(ttk.Label(box, text=STEP_HINTS[hint], style="Hint.TLabel", justify="left", width=1),
                           minimum=px(160)).pack(fill="x", pady=(px(4), 0))
        return box

    # ------------------------------------------------------------- list
    def status(self, name):
        snapshot = self.app.catalog_page.snapshot
        if snapshot is None: return "Library not loaded"
        if library_match(name, snapshot): return "In library"
        state = run_state(self.data, suggested_folder(name) + "-" + suggested_label(name))
        if state.get("pull_request"): return "Pull request open"
        if state.get("delegation_deployed"): return "Delegation created"
        return "Not onboarded"

    def update(self):
        """The client list or the rule library changed: mark every client again and redraw."""
        self.rows = [(client["name"], self.status(client["name"])) for client in self.app.clients]
        self.render()

    def opened(self):
        library = self.app.catalog_page
        if library.snapshot is None and not library.error.get() and not self.app.busy and not library.loading:
            self.app.root.after_idle(library.auto_load)
        self.update()

    def render(self):
        self.render_soon.cancel()
        self.tree.delete(*self.tree.get_children())
        needle, todo = self.search.get().strip().casefold(), self.filter.get() == "todo"
        for index, (name, status) in enumerate(self.rows):
            if todo and status == "In library": continue
            if needle and needle not in name.casefold(): continue
            self.tree.insert("", "end", iid=str(index), values=(name, status), image=kit.dot(STATUS_TONES[status], self.tree))
        kit.sort_items(self.tree)
        waiting = sum(status != "In library" for _, status in self.rows)
        loaded = self.app.catalog_page.snapshot is not None
        self.list_card.subtitle_var.set(f"{len(self.rows)} clients  ·  {waiting} not in the rule library" if loaded
                                        else "Load the rule library to see which clients it has.")
        match = next((iid for iid in self.tree.get_children() if self.rows[int(iid)][0] == self.current), None)
        if match is not None:
            self.tree.selection_set(match); self.tree.see(match)
        if self.tree.get_children(): self.empty.hide()
        elif not self.rows: self.empty.show("Add clients on Connect first.", ("Go to Connect", lambda: self.app.show_page("connect")))
        elif todo and not needle: self.empty.show("Every client is in the rule library.", ("Show all clients", lambda: self.filter.set("all")))
        else: self.empty.show("No client matches your search.", ("Clear search", lambda: self.search.set("")))
        self.detail()

    def selected(self, event=None):
        selection = self.tree.selection()
        name = self.rows[int(selection[0])][0] if selection else None
        if name == self.current: return
        self.current, self.reviewed, self.pull_request = name, None, None
        if name:
            self.folder.set(suggested_folder(name))
            self.environment.set(next(k for k, v in ENVIRONMENTS.items() if v == suggested_label(name)))
            self.pull_request = run_state(self.data, self.target()).get("pull_request")
            kit.set_text(self.plan, "")
            self.say("")
        self.detail()

    # ------------------------------------------------------------- detail
    def connected(self):
        """The selected workspace on Connect, when Connect is signed in for the client chosen here; else None."""
        app = self.app
        if not self.current or app.session is None or not app.workspace: return None
        return app.workspace if app.vars["client_name"].get() == self.current else None

    def workspace_label(self):
        return ENVIRONMENTS[self.environment.get()]

    def target(self):
        return self.folder.get().strip() + "-" + self.workspace_label()

    def detail(self):
        card = self.detail_card
        if not self.current:
            card.title_var.set("Onboard a client"); card.subtitle_var.set(DETAIL_SUBTITLE)
            for part in (self.banner, self.pill, self.steps): part.pack_forget()
            self.detail_empty.show("Select a client to onboard it: the app checks its tenant and the rule library first, "
                                   "and changes nothing until you select Onboard client.")
            return
        self.detail_empty.hide()
        status = dict(self.rows).get(self.current, "Not onboarded")
        card.title_var.set("Onboard " + self.current)
        card.subtitle_var.set("Adds its workspace to the rule library through a Lighthouse delegation and a pull request.")
        self.pill.set(status, STATUS_TONES[status])
        if not self.pill.winfo_manager(): self.pill.pack(anchor="w", pady=(0, px(14)))
        if not self.steps.winfo_manager(): self.steps.pack(fill="both", expand=True)
        workspace = self.connected()
        self.shown_key = (workspace or {}).get("workspace_id")
        if workspace:
            self.signin_text.set(f"Signed in. Workspace {workspace['workspace_name']} is selected on Connect.")
            self.workspace.set([("Tenant", workspace["tenant_id"]), ("Subscription", workspace["subscription_id"]),
                                ("Resource group", workspace["resource_group"]), ("Workspace", workspace["workspace_name"]),
                                ("Workspace ID", workspace["workspace_id"])],
                               mono={"Tenant", "Subscription", "Workspace ID"})
            if not self.workspace.winfo_manager(): self.workspace.pack(fill="x", pady=(px(8), 0))
            self.signin_button.configure(text="Change on Connect")
            if not self.again_button.winfo_manager(): self.again_button.pack(side="left", padx=(px(8), 0))
        else:
            self.again_button.pack_forget()
            self.signin_text.set(f"Sign in to {self.current} on Connect and choose its Sentinel workspace, then come back here.")
            self.workspace.pack_forget()
            self.signin_button.configure(text="Sign in on Connect")
        self.path.set(f"clients/{self.folder.get().strip() or '<folder>'}/{self.target()}.yml")
        if status == "In library":
            self.say(f"{self.current} is already in the rule library. Onboarding again is only needed for another workspace.",
                     "success")
        self.sync()

    def sync(self):
        idle = not self.app.busy
        ready = bool(self.connected())
        if self.current and (self.connected() or {}).get("workspace_id") != self.shown_key:
            # A sign-in (or sign-out) changed the workspace: redraw the details, then come back here.
            if self.reauth == self.current and ready:
                self.reauth = None
                self.say(f"Signed in to {self.current} again. Select Check.", "success")
                self.app.log(f"Signed in to {self.current} again; workspace {self.connected()['workspace_name']} "
                             "is selected.", "onboarding")
            self.detail(); return
        self.check_button.configure(state="normal" if idle and ready else "disabled")
        self.onboard_button.configure(state="normal" if idle and ready and self.reviewed else "disabled")
        self.pr_button.configure(state="normal" if self.pull_request else "disabled")
        self.signin_button.configure(state="normal" if idle else "disabled")
        self.again_button.configure(state="normal" if idle else "disabled")
        for widget in (self.folder_entry,): widget.configure(state="normal" if idle else "disabled")
        self.label_box.configure(state="readonly" if idle else "disabled")
        # Blue marks the next step: Check, then Onboard client; Open pull request once there is one.
        lead = self.onboard_button if self.reviewed else self.pr_button if self.pull_request else self.check_button
        for button in (self.check_button, self.onboard_button, self.pr_button):
            button.configure(style=("Primary.TButton" if button is lead else "Secondary.TButton"))

    def say(self, text, tone="info", action=None):
        self.notice.set(text); self.banner.tone(tone); self.banner.set_action(*(action or (None, None)))
        if text and not self.banner.winfo_manager():
            first = self.pill if self.pill.winfo_manager() else self.steps if self.steps.winfo_manager() else None
            self.banner.pack(fill="x", pady=(0, px(12)), **({"before": first} if first else {}))
        elif not text: self.banner.pack_forget()

    def settings_changed(self):
        if self.reviewed is not None:
            self.reviewed = None
            self.say("The client file changed. Check again before onboarding.", "warning")
        if self.current: self.path.set(f"clients/{self.folder.get().strip() or '<folder>'}/{self.target()}.yml")
        self.sync()

    def go_connect(self):
        """Choose this client on Connect (unless it is already the one there) and show Connect."""
        app = self.app
        if app.busy or not self.current: return
        if app.vars["client_name"].get() != self.current:
            app.vars["client_name"].set(self.current); app.client_changed(focus=False)
        app.show_page("connect")

    def sign_in_again(self):
        """Sign in to this client afresh without leaving Onboarding. Connect's sign-in signs the old session out
        itself, without the sign-out question about removing Contributor, then selects the same workspace again."""
        app = self.app
        if app.busy or not self.current: return
        if app.vars["client_name"].get() != self.current:
            app.vars["client_name"].set(self.current); app.client_changed(focus=False)
        self.reauth, self.reviewed = self.current, None
        self.say(f"Signing in to {self.current} again. Finish the Microsoft sign-in; any Contributor role you added "
                 "stays. Connect has Cancel sign-in.", "info")
        app.log(f"Signing in to {self.current} again. The sign-in steps are in Session activity on Connect.", "onboarding")
        app.login()

    # ------------------------------------------------------------- run
    def config(self):
        fields = dict(self.app.settings, rule_path=DEFAULT_RULE, allow_missing_mitre=True)
        return config_from_workspace(self.connected(), self.folder.get().strip(), self.workspace_label(), fields)

    def run(self, apply):
        if self.app.busy or not self.connected(): return
        try:
            config = self.config()
        except Stop as error:
            self.say(str(error), "danger"); return
        if apply:
            if config != self.reviewed:
                self.say("Check these settings before onboarding.", "warning"); return
            if not kit.confirm(self.app.root, "Onboard " + self.current,
                               f"This creates an Azure Lighthouse delegation in {self.current}'s tenant, on subscription "
                               f"{config['subscription_id']}, and opens a pull request adding "
                               f"clients/{config['client']}/{config['client']}-{config['workspace_label']}.yml to the rule "
                               "library.\n\nNothing deploys until the pull request is reviewed and merged.",
                               ok="Onboard client"):
                return
        session, name = self.app.session, self.current
        def done(result):
            summary, output = result
            kit.set_text(self.plan, output)
            match = PR_LINK.search(output)
            if match: self.pull_request = match.group(1)
            if apply:
                self.reviewed = None
                self.say(f"{name} onboarded. Merge its pull request, then select Refresh library.", "success")
                self.app.flash(name + " onboarded.")
                self.update()
            else:
                self.reviewed = config
                self.say("Checked. Read the plan, then select Onboard client.", "success")
        kit.run_in_dialog(self.app, self.split, ("Onboarding " if apply else "Checking ") + name + "…",
                          lambda: onboard_run(session, config, apply), done, controls=self.controls, say=self.say,
                          page="onboarding", on_error=self.failed, after=self.sync,
                          log_as="Onboarding " + name + ":", log_text=stopped_part)

    def failed(self, error):
        """Show the run's output with the reason at its end in red, and name the reason in the banner."""
        self.reviewed = None
        kit.set_text(self.plan, error)
        lines = error.split("\n")
        start = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("STOPPED:")), 0)
        reason = next((line.strip() for line in lines[start:] if line.strip()), "")
        reason = (reason[len("STOPPED:"):].strip() if reason.startswith("STOPPED:") else reason).rstrip(".")
        self.plan.tag_add("danger", f"{start + 1}.0", "end")
        stale = bool(STALE_ACCESS.search(error))
        self.say("Stopped: " + ((reason[:200] + "…" if len(reason) > 200 else reason + ".") if reason else "the step failed.")
                 + (" If you just added a role, select Sign in again, then Check." if stale else
                    " The details are at the end of the plan."), "danger",
                 ("Sign in again", self.sign_in_again) if stale else None)
        self.plan.see("end")

    def open_pr(self):
        if self.pull_request: webbrowser.open(self.pull_request)
