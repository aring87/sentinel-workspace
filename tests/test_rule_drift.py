"""Drift between the rule library and a workspace's live rules: offline, with in-memory fakes only."""
import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch
from sentinel_app import catalog_page, desktop_backend as backend, desktop_app as ui, drift_page, rule_schema, rules_page
from sentinel_app.repository_catalog import catalog
from sentinel_app.rule_drift import DIFFERENT, LIVE_ONLY, MISSING, drift, match_targets
import test_live_rules
from test_desktop import SUB, TENANT, WORKSPACE, WS

A, B, C, D, E, F = (f"{c * 8}-1111-4111-8111-111111111111" for c in "abcdef")
MANAGING = "99999999-9999-4999-8999-999999999999"


def rule_file(rule_id, name, severity="Medium", enabled=True, **extra):
    return json.dumps(dict(id=rule_id, name=name, severity=severity, enabled=enabled, **extra)).encode()


def target_file(target, azure, rules, enabled=True):
    client = target.split("-")[0]
    return json.dumps(dict(version=1, target=target, client=client, enabled=enabled, azure=azure, rules=rules)).encode()


def library(acme_enabled=True, acme_azure=None, extra=None):
    """Five rules: acme's target (the connected workspace, by workspace ID) is assigned A, B (raised to
    High), C and a file the library lacks; D is assigned only to bluesage, E to nobody."""
    files = {"rules/sentinel/a.yml": rule_file(A, "Alpha", "High", queryFrequency="PT1H"),
             "rules/sentinel/b.yml": rule_file(B, "Bravo", "Medium"),
             "rules/sentinel/c.yml": rule_file(C, "Charlie", "Low", enabled=False),
             "rules/sentinel/d.yml": rule_file(D, "Delta", "Low"),
             "rules/sentinel/e.yml": rule_file(E, "Echo", "Informational"),
             "clients/acme/acme-primary.yml": target_file(
                 "acme-primary", acme_azure or dict(tenant_id=MANAGING, workspace_id=WS.upper(), workspace_name="law-acme"),
                 [dict(path="rules/sentinel/a.yml"), dict(path="rules/sentinel/b.yml", overrides=dict(severity="High")),
                  dict(path="rules/sentinel/c.yml"), dict(path="rules/sentinel/gone.yml")], acme_enabled),
             "clients/bluesage/bluesage-primary.yml": target_file(
                 "bluesage-primary", dict(workspace_id="12121212-1212-4212-8212-121212121212", workspace_name="law-blue"),
                 [dict(path="rules/sentinel/d.yml")])}
    files.update(extra or {})
    return catalog(files, "synthetic", "one")


def live(rule_id, name, enabled=True, severity="Medium", kind="Scheduled", **props):
    return dict(name=rule_id, kind=kind, properties=dict(displayName=name, enabled=enabled, severity=severity, **props))


# A in step (its schedule differs, which drift does not flag), B still Medium (the override says High),
# C missing, D assigned elsewhere, and a built-in rule the library doesn't have.
RECORDS = [live(A.upper(), "Alpha", severity="High", queryFrequency="PT2H"), live(B, "Bravo", severity="Medium"),
           live(D, "Delta", severity="Low"), live("fusion-rule", "Advanced multistage attack", severity="High", kind="Fusion")]


class MatchTests(unittest.TestCase):
    def clients(self, *azures):
        return [dict(target=f"t{index}-primary", raw=dict(azure=azure)) for index, azure in enumerate(azures)]

    def test_workspace_id_decides_even_when_the_tenant_is_the_managing_one(self):
        clients = self.clients(dict(tenant_id=TENANT, workspace_name=WORKSPACE["workspace_name"]),
                               dict(tenant_id=MANAGING, workspace_id=WS.upper()))
        found, how = match_targets(clients, WORKSPACE)
        self.assertEqual(([client["target"] for client in found], how), (["t1-primary"], "workspace ID"))

    def test_destination_then_tenant_and_name_when_no_workspace_id_matches(self):
        destination = dict(subscription_id=SUB.upper(), resource_group="RG-Example-Sentinel",
                           workspace_name=WORKSPACE["workspace_name"])
        found, how = match_targets(self.clients(dict(destination, workspace_id="other")), WORKSPACE)
        self.assertEqual((len(found), how), (1, "subscription, resource group and workspace name"))
        found, how = match_targets(self.clients(dict(tenant_id=TENANT, workspace_name=WORKSPACE["workspace_name"])), WORKSPACE)
        self.assertEqual((len(found), how), (1, "tenant and workspace name"))

    def test_a_tenant_or_name_alone_never_matches(self):
        clients = self.clients(dict(tenant_id=TENANT), dict(workspace_name=WORKSPACE["workspace_name"]),
                               dict(tenant_id=TENANT, workspace_name="another-law"), dict())
        self.assertEqual(match_targets(clients, WORKSPACE), ([], None))


class DriftTests(unittest.TestCase):
    def test_missing_different_and_live_only_rules(self):
        result = drift(library(), RECORDS, WORKSPACE)
        self.assertEqual((result["status"], result["client"]["target"], result["how"]), ("ok", "acme-primary", "workspace ID"))
        rows = [(entry["kind"], entry["name"]) for entry in result["entries"]]
        self.assertEqual(rows, [(MISSING, "Charlie"), (DIFFERENT, "Bravo"),
                                (LIVE_ONLY, "Advanced multistage attack"), (LIVE_ONLY, "Delta")])
        different = result["entries"][1]
        self.assertEqual(different["differences"], [("Severity", "High", "Medium")])  # The target's override counts.
        self.assertEqual(different["overrides"], dict(severity="High"))
        # Delta is in the library (assigned elsewhere); the Fusion rule isn't in it at all.
        self.assertEqual([entry["rule"] is not None for entry in result["entries"][2:]], [False, True])
        self.assertEqual((result["in_sync"], result["assigned"]), (1, 3))  # Alpha: rule IDs match whatever their case.
        self.assertEqual(result["unavailable"], ["rules/sentinel/gone.yml"])

    def test_a_live_rule_on_the_retired_list_is_marked_retired(self):
        gone = "7a4bb732-83a5-4817-b27a-086ffab5c44a"
        retired = json.dumps(dict(version=1, retired=[dict(id=gone, name="Old rule", path="rules/sentinel/old.yml",
                                                           retired="2026-12-01", reason="Replaced")])).encode()
        result = drift(library(extra={"rules/retired.yml": retired}), RECORDS + [live(gone.upper(), "Old rule")], WORKSPACE)
        entries = {entry["name"]: entry for entry in result["entries"]}
        self.assertEqual(entries["Old rule"]["retired"]["retired"], "2026-12-01")
        self.assertIsNone(entries["Advanced multistage attack"]["retired"])  # Not in the library, not retired.
        self.assertIsNone(entries["Delta"]["retired"])  # In the library, assigned elsewhere.
        self.assertEqual(drift_page.drift_text(entries["Old rule"]), "Retired from library")
        self.assertEqual(drift_page.DriftPage.action(entries["Old rule"]), "retire")

    def test_client_rules_are_left_out_on_both_sides(self):
        own, others = "f0f0f0f0-0000-4000-8000-000000000001", "f0f0f0f0-0000-4000-8000-000000000002"
        extra = {"rules/sentinel/clients/acme/own.yml": rule_file(own, "Acme own rule", "Low"),
                 "rules/sentinel/clients/bluesage/theirs.yml": rule_file(others, "Bluesage own rule", "Low")}
        snapshot = library(extra=extra)
        acme = next(client for client in snapshot["clients"] if client["target"] == "acme-primary")
        acme["assignments"].append(dict(path="rules/sentinel/clients/acme/own.yml"))
        records = RECORDS + [live(others, "Bluesage own rule", severity="Low")]  # Acme's own rule isn't live: not missing.
        result = drift(snapshot, records, WORKSPACE)
        names = [entry["name"] for entry in result["entries"]]
        self.assertNotIn("Acme own rule", names); self.assertNotIn("Bluesage own rule", names)
        self.assertEqual((result["assigned"], result["client_rules"]), (3, 1))

    def test_enabled_override_and_unset_values(self):
        files = {"rules/sentinel/f.yml": json.dumps(dict(id="f", name="Foxtrot", severity="High")).encode(),
                 "clients/acme/acme-primary.yml": target_file(
                     "acme-primary", dict(workspace_id=WS),
                     [dict(path="rules/sentinel/a.yml", overrides=dict(enabled=False)), dict(path="rules/sentinel/f.yml")])}
        snapshot = library(extra=files)
        records = [live(A, "Alpha", enabled=True, severity="high"), live("F", "Foxtrot", enabled=None, severity="High")]
        entries = drift(snapshot, records, WORKSPACE)["entries"]
        # The override switches Alpha off; severities compare without case. Foxtrot sets no enabled
        # value, so its workspace state isn't drift.
        self.assertEqual([(entry["name"], entry["differences"]) for entry in entries],
                         [("Alpha", [("State", "Disabled", "Enabled")])])

    def test_no_target_and_several_targets(self):
        self.assertEqual(drift(library(), RECORDS, dict(WORKSPACE, workspace_id="0" * 8))["status"], "no_target")
        twin = {"clients/twin/twin-primary.yml": target_file("twin-primary", dict(workspace_id=WS), [])}
        result = drift(library(extra=twin), RECORDS, WORKSPACE)
        self.assertEqual((result["status"], result["targets"]), ("ambiguous", ["acme-primary", "twin-primary"]))
        self.assertEqual(result["entries"], [])


class DriftPageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        # Nothing here may reach Azure or GitHub: the readers fail loudly if anything calls them.
        for p in (patch.object(ui, "DATA", self.data), patch.object(backend, "DATA", self.data),
                  patch.object(ui, "create_handoff", return_value=None),
                  patch.object(rules_page, "list_rules", side_effect=AssertionError("Azure read")),
                  patch.object(catalog_page.GitHubReader, "load", side_effect=AssertionError("GitHub read"))):
            p.start(); self.addCleanup(p.stop)
        self.start()

    def start(self, **settings):
        if settings: (self.data / "settings.json").write_text(json.dumps(settings))
        self.root = tk.Tk(); self.root.withdraw(); self.app = ui.App(self.root); self.root.update()
        self.page = self.app.drift_page
        self.addCleanup(self.close, self.root)

    def close(self, root):
        try:
            for timer in root.tk.call("after", "info"): root.after_cancel(timer)
            root.destroy()
        except tk.TclError:
            pass

    def connect(self, records=RECORDS, status="collected"):
        """Signed in to the sample workspace with ``records`` read from it, as the Workspace rules view does."""
        app = self.app; app.session = object(); app.workspace = dict(WORKSPACE)
        with patch.object(app, "work", side_effect=lambda title, task, done, **kw: done(dict(records=records, status=status))):
            app.rules_page.load()

    def load_library(self, snapshot=None):
        self.app.catalog_page.snapshot = snapshot or library(); self.app.catalog_page.render()

    def open(self):
        self.app.show_page("rules"); self.app.rule_view.set("drift"); self.root.update()

    def rows(self):
        return [self.page.tree.full_values(item) for item in self.page.tree.get_children()]

    def labels(self):
        return [self.page.filter_bar.items[value].cget("text") for value in self.page.filter_bar.order]

    def test_client_picker_lists_targets_and_connects_to_the_chosen_one(self):
        far = "34343434-3434-4343-8343-343434343434"
        extra = {"clients/far/far-primary.yml": target_file(
            "far-primary", dict(tenant_id=MANAGING, subscription_id="56565656-5656-4565-8565-565656565656",
                                resource_group="rg-far", workspace_name="law-far", workspace_id=far.upper()),
            [dict(path="rules/sentinel/a.yml")])}
        self.connect(); self.open(); self.load_library(library(extra=extra))
        self.assertEqual(list(self.page.client_box.cget("values")), ["acme-primary", "bluesage-primary", "far-primary"])
        self.assertEqual(self.page.client.get(), "acme-primary")  # The connected workspace's target.
        app = self.app
        app.subscriptions = [dict(id="56565656-5656-4565-8565-565656565656", tenantId=MANAGING, name="Far")]
        app.subscriptions_listed = True
        app.subbox.configure(values=["Far"])
        # A target whose subscription this sign-in can't see: a warning, and the picker goes back.
        with patch.object(app, "flash") as flash:
            self.page.client.set("bluesage-primary"); self.page.client_chosen()
        self.assertIn("isn't visible to this sign-in", flash.call_args[0][0])
        self.assertEqual(self.page.client.get(), "acme-primary")
        # A reachable target: its subscription is chosen, and its workspace once the list arrives.
        with patch.object(app, "subscription_changed") as changed:
            self.page.client.set("far-primary"); self.page.client_chosen()
        changed.assert_called_once_with()
        self.assertEqual((app.subbox.current(), app.wanted_workspace), (0, far))
        rows = [dict(workspace_id="77777777-7777-4777-8777-777777777777", workspace_name="law-other", resource_group="rg"),
                dict(workspace_id=far, workspace_name="law-far", resource_group="rg-far", subscription_id="s", tenant_id=MANAGING)]
        with patch.object(app, "work", side_effect=lambda title, task, done, **kw: done(rows)), \
             patch.object(app, "workspace_changed") as chosen, patch.object(app, "flash"):
            app.discover()
        self.assertEqual(app.wsbox.current(), 1)  # The target's workspace, not the first one.
        self.assertIsNone(app.wanted_workspace)

    def test_all_clients_reads_in_the_background_and_opens_a_client(self):
        from sentinel_app import fleet_dialog
        self.connect(); self.open(); self.load_library()
        app = self.app
        self.assertEqual(str(self.page.fleet_button.cget("state")), "normal")
        app.subscriptions_listed = True
        rows = [dict(target="acme-primary", client="acme", missing=1, different=1, not_assigned=1, not_in_library=1,
                     retired=0, in_sync=1, client_rules=0, status="Compared"),
                dict(target="bluesage-primary", client="bluesage", missing="", different="", not_assigned="",
                     not_in_library="", retired="", in_sync="", client_rules="",
                     status="Couldn't read: AuthorizationFailed")]
        shown = []
        real = fleet_dialog.FleetDialog
        with patch.object(drift_page, "fleet", return_value=rows) as read, \
             patch.object(drift_page, "FleetDialog", side_effect=lambda *args: shown.append(real(*args)) or shown[-1]), \
             patch.object(app, "work", side_effect=lambda title, task, done, **kw: done(task())):
            self.page.all_clients()
        read.assert_called_once()
        box = shown[0]
        self.assertEqual(box.window.title(), "All clients")
        # The client with drift leads; the unreadable one follows with its reason.
        self.assertEqual([box.tree.item(item, "values")[0] for item in box.tree.get_children()],
                         ["acme-primary", "bluesage-primary"])
        with patch.object(self.page, "open_client") as opened:
            box.tree.selection_set("0"); box.open_selected()
        opened.assert_called_once_with("acme-primary")
        self.assertFalse(box.window.winfo_exists())

    def test_explains_what_it_needs_before_comparing(self):
        self.open()
        self.assertIn("Sign in and choose a workspace", self.page.empty.text.get())
        self.assertEqual(self.page.empty.button.cget("text"), "Go to Connect")
        self.assertEqual(str(self.page.refresh_button.cget("state")), "disabled")
        self.connect()
        self.assertIn("Load the rule library to compare it with law-example-sentinel", self.page.empty.text.get())
        self.assertEqual(self.page.empty.button.cget("text"), "Choose folder…")  # The library view's own way in.
        self.assertEqual(str(self.page.refresh_button.cget("state")), "normal")
        self.assertEqual(self.labels(), ["All", "Missing", "Different", "Only in workspace"])
        self.app.rules_page.loading = True; self.page.update()
        self.assertIn("Reading the rules from law-example-sentinel", self.page.empty.text.get())

    def test_lists_drift_for_the_connected_clients_target(self):
        self.connect(); self.open(); self.load_library()
        self.assertEqual(self.rows(), [
            ("Charlie", "Missing from workspace", "Disabled · Low", "—"),
            ("Bravo", "Severity differs", "Enabled · High", "Enabled · Medium"),
            ("Advanced multistage attack", "Not in library (built-in)", "—", "Enabled · High"),
            ("Delta", "Not assigned here", "—", "Enabled · Low")])
        self.assertEqual(self.labels(), ["All 4", "Missing 1", "Different 1", "Only in workspace 2"])
        self.assertIn("acme-primary's baseline, against law-example-sentinel", self.page.summary.get())
        self.assertIn("1 rule in step", self.page.summary.get())
        self.assertIn("1 rule assigned to acme-primary is not in the library", self.page.notice.get())
        self.page.filter.set(MISSING); self.assertEqual([row[0] for row in self.rows()], ["Charlie"])
        self.page.filter.set("all"); self.page.search.set("fusion"); self.page.render_soon.flush()
        self.assertEqual([row[0] for row in self.rows()], ["Advanced multistage attack"])  # The rule ID is searched too.
        self.page.search.set("zzz"); self.page.render_soon.flush()
        self.assertEqual(self.page.empty.text.get(), "No drift matches “zzz”.")
        self.page.empty.button.invoke(); self.assertEqual(len(self.rows()), 4)

    def test_a_drifted_rule_shows_both_sides(self):
        self.connect(); self.open(); self.load_library()
        self.page.tree.selection_set("1"); self.page.selected()
        self.assertEqual(self.page.detail_card.title_var.get(), "Bravo")
        self.assertIn("severity is Medium in the workspace, High in the library", self.page.explanation.get())
        compare = {self.page.compare.full_values(item)[0]: (self.page.compare.full_values(item)[1:],
                                                            "differs" in self.page.compare.item(item, "tags"))
                   for item in self.page.compare.get_children()}
        self.assertEqual(compare["Severity"], (("High", "Medium"), True))
        self.assertEqual(compare["State"], (("Enabled", "Enabled"), False))
        self.assertNotIn("Name", compare)  # The same on both sides, and already the title.
        facts = dict(zip((key.cget("text") for key in self.page.facts.keys), (value.full_text for value in self.page.facts.values)))
        self.assertEqual((facts["Rule ID"], facts["File"], facts["Target"], facts["Overrides"]),
                         (B, "rules/sentinel/b.yml", "acme-primary", 'severity: "High"'))
        self.assertEqual(json.loads(self.page.library_raw.text.get("1.0", "end"))["severity"], "High")  # With the override.
        self.assertEqual(json.loads(self.page.live_raw.text.get("1.0", "end"))["properties"]["severity"], "Medium")
        self.assertTrue(self.page.library_raw.row.winfo_manager() and self.page.live_raw.row.winfo_manager())
        # Both disclosures open in order, each JSON under its own toggle.
        self.page.live_raw.toggle(True); self.page.library_raw.toggle(True)
        packed = self.page.detail_area.inner.pack_slaves()
        order = [packed.index(part) for part in (self.page.library_raw.row, self.page.library_raw.frame,
                                                 self.page.live_raw.row, self.page.live_raw.frame)]
        self.assertEqual(order, sorted(order))
        # A missing rule has only the library side.
        self.page.tree.selection_set("0"); self.page.selected()
        self.assertIn("isn't in law-example-sentinel", self.page.explanation.get())
        self.assertFalse(self.page.live_raw.row.winfo_manager())
        self.assertEqual({self.page.compare.full_values(item)[2] for item in self.page.compare.get_children()}, {"—"})

    def test_comparing_again_keeps_the_selected_rule(self):
        self.connect(); self.open(); self.load_library()
        self.page.tree.selection_set("1"); self.page.selected()
        self.connect(RECORDS[::-1])  # Refresh: the same rules, read again.
        self.assertEqual(self.page.detail_card.title_var.get(), "Bravo")
        self.assertEqual(self.page.tree.full_values(self.page.tree.selection()[0])[0], "Bravo")
        fixed = [live(B, "Bravo", severity="High") if row["name"] == B else row for row in RECORDS]
        self.connect(fixed)  # Fixed in Sentinel: it leaves the list, and the details.
        self.assertNotIn("Bravo", [row[0] for row in self.rows()])
        self.assertEqual(self.page.detail_card.title_var.get(), "Drift details")

    def test_warns_when_the_comparison_is_incomplete(self):
        self.connect(status="error"); self.open(); self.load_library(library(acme_enabled=False))
        notice = self.page.notice.get()
        self.assertIn("acme-primary is switched off in the library", notice)
        self.assertIn("Not every rule could be read from law-example-sentinel", notice)
        self.assertTrue(self.page.banner.winfo_manager())
        self.connect(records=[], status="error")
        self.assertIn("The rules couldn't be read from law-example-sentinel", self.page.empty.text.get())
        self.assertFalse(self.page.banner.winfo_manager())

    def test_no_target_several_targets_and_no_drift(self):
        self.connect(); self.open()
        self.load_library(library(acme_azure=dict(workspace_name="law-acme")))
        self.assertIn("No client target in the rule library deploys to law-example-sentinel", self.page.empty.text.get())
        self.assertEqual(self.rows(), [])
        twin = {"clients/twin/twin-primary.yml": target_file("twin-primary", dict(workspace_id=WS), [])}
        self.load_library(library(extra=twin))
        self.assertIn("2 library targets deploy to law-example-sentinel: acme-primary, twin-primary", self.page.empty.text.get())
        only = {"clients/acme/acme-primary.yml": target_file("acme-primary", dict(workspace_id=WS), [dict(path="rules/sentinel/a.yml")])}
        self.connect([live(A, "Alpha", severity="High")]); self.load_library(library(extra=only))
        self.assertEqual(self.page.empty.text.get(),
                         "No drift. The 1 baseline rule assigned to acme-primary match law-example-sentinel, "
                         "and law-example-sentinel has no other rules outside its client rules.")

    def test_reads_only_through_the_other_views(self):
        self.connect(); self.load_library()
        with patch.object(self.app, "work", side_effect=AssertionError("drift started a read")):
            self.open(); self.page.tree.selection_set("1"); self.page.selected(); self.root.update()
            self.page.filter.set(DIFFERENT); self.page.search.set("bravo"); self.page.render_soon.flush()
        with patch.object(self.app.rules_page, "load") as rules, patch.object(self.app.catalog_page, "load") as library_:
            self.app.refresh_current(); self.page.refresh_library()  # F5, and Refresh library.
        rules.assert_called_once_with(); library_.assert_called_once_with()

    def test_opening_drift_reads_the_saved_github_library_once(self):
        self.close(self.root); self.start(github_owner="example", github_repo="detections")
        self.connect()
        with patch.object(self.app.catalog_page, "load") as load:
            self.open(); self.root.update()
            load.assert_called_once_with()
            self.page.update(); self.root.update()  # Comparing again doesn't read it again.
            load.assert_called_once_with()

    def test_row_menu_opens_either_side(self):
        self.connect(); self.open(); self.load_library()
        entries = dict((label, command) for label, command, *rest in filter(None, self.page.row_menu("1")))
        entries["Show in Workspace rules"]()
        self.assertEqual(self.app.rule_view.get(), "workspace")
        self.assertEqual(self.app.rules_page.detail_card.title_var.get(), "Bravo")
        self.app.rule_view.set("drift"); self.root.update()
        dict((label, command) for label, command, *rest in filter(None, self.page.row_menu("1")))["Show in Rule library"]()
        self.assertEqual((self.app.rule_view.get(), self.app.catalog_page.view.get()), ("repository", "Rules"))
        self.assertEqual(self.app.catalog_page.detail_card.title_var.get(), "Bravo")
        missing = [entry for label, command, *entry in filter(None, self.page.row_menu("0"))
                   if label == "Show in Workspace rules"]
        self.assertEqual(missing, [[False]])  # Nothing live to show for a missing rule.

    def menu(self, iid):
        return {label: (command, *rest) for label, command, *rest in filter(None, self.page.row_menu(iid))}

    def test_a_retired_rule_offers_delete_retired_rules_for_this_client(self):
        gone = "7a4bb732-83a5-4817-b27a-086ffab5c44a"
        retired = json.dumps(dict(version=1, retired=[dict(id=gone, name="Old rule", path="rules/sentinel/old.yml",
                                                           retired="2026-12-01", reason="Replaced")])).encode()
        self.connect(RECORDS + [live(gone, "Old rule")]); self.open()
        self.load_library(library(extra={"rules/retired.yml": retired}))
        iid = {self.page.entries[int(item)]["name"]: item for item in self.page.tree.get_children()}
        self.assertIn("Retired from library", self.page.tree.full_values(iid["Old rule"]))
        self.page.tree.selection_set(iid["Old rule"]); self.page.selected()
        self.assertEqual(self.page.action_button.cget("text"), "Delete retired rules…")
        self.assertIn("deleted from the library on 2026-12-01 (Replaced)", self.page.explanation.get())
        self.assertTrue(self.menu(iid["Old rule"])["Delete retired rules…"][1])
        with patch.object(self.app.catalog_page, "duplicates_problem", return_value=None), \
             patch.object(drift_page, "DuplicateDialog") as dialog:
            self.page.act()
        dialog.assert_called_once_with(self.app, self.app.catalog_page.snapshot, preselect=("acme-primary",),
                                       mode="retire-preview")

    def test_each_drifted_rule_offers_the_step_that_brings_it_in_step(self):
        self.connect(); self.open(); self.load_library()
        shown = []
        for iid in ("0", "1", "2", "3"):  # Charlie missing, Bravo different, the Fusion rule, Delta assigned elsewhere.
            self.page.tree.selection_set(iid); self.page.selected()
            shown.append(self.page.action_button.cget("text") if self.page.actions.winfo_manager() else None)
            menu = self.menu(iid)
            self.assertEqual((menu["Assign to this client…"][1], menu["Preview and deploy…"][1]),
                             (shown[-1] == "Assign to this client…", shown[-1] == "Preview and deploy…"))
        self.assertEqual(shown, ["Preview and deploy…", "Preview and deploy…", None, "Assign to this client…"])
        self.assertIn("acme-primary", self.page.action_button.tooltip_text)
        self.app.set_busy(True, immediate=True)
        try:
            self.assertEqual(str(self.page.action_button.cget("state")), "disabled")
            self.assertFalse(self.menu("3")["Assign to this client…"][1])
        finally:
            self.app.set_busy(False)

    def test_actions_open_the_library_dialogs_for_this_client(self):
        self.connect(); self.open()
        # A local folder can't take an assignment or a preview: say why, and open nothing.
        self.load_library()
        self.page.tree.selection_set("3"); self.page.selected()
        with patch("sentinel_app.drift_page.kit.alert") as alert, \
                patch("sentinel_app.drift_page.AssignmentDialog") as dialog:
            self.page.action_button.invoke()
        dialog.assert_not_called()
        self.assertIn("private GitHub repository", alert.call_args.args[2])
        # From the team's GitHub library, each opens the Rule library's dialog with this client ticked.
        snapshot = dict(library(), repository="example/detections", private=True, can_push=True, issues=[])
        self.load_library(snapshot)
        self.page.tree.selection_set("3"); self.page.selected()
        with patch("sentinel_app.drift_page.AssignmentDialog") as dialog: self.page.action_button.invoke()
        args, kwargs = dialog.call_args
        self.assertEqual((args[2]["path"], kwargs), ("rules/sentinel/d.yml", dict(preselect=("acme-primary",), enabled=True)))
        with patch("sentinel_app.drift_page.PreviewDialog") as dialog: self.menu("1")["Preview and deploy…"][0]()
        args, kwargs = dialog.call_args
        self.assertEqual((args[2]["path"], kwargs), ("rules/sentinel/b.yml", dict(preselect=("acme-primary",))))
        # Library issues block both, as they do in the Rule library.
        self.load_library(dict(snapshot, issues=["broken"]))
        with patch("sentinel_app.drift_page.kit.alert") as alert, patch("sentinel_app.drift_page.PreviewDialog") as dialog:
            self.menu("0")["Preview and deploy…"][0]()
        dialog.assert_not_called()
        self.assertIn("Fix the library issues", alert.call_args.args[2])

    def test_several_selected_rules_are_assigned_together_at_their_live_states(self):
        # Echo is in the library, assigned to nobody, and live here switched off.
        self.connect(RECORDS + [live(E, "Echo", enabled=False, severity="Informational")]); self.open()
        self.load_library(dict(library(), repository="example/detections", private=True, can_push=True, issues=[]))
        iid = {self.page.entries[int(item)]["name"]: item for item in self.page.tree.get_children()}
        self.page.tree.selection_set((iid["Delta"], iid["Echo"], iid["Bravo"])); self.page.selected()
        self.assertEqual(self.page.action_button.cget("text"), "Assign 2 rules to this client…")
        self.assertIn("1 selected rule with another kind of drift is left out", self.page.action_button.tooltip_text)
        menu = self.menu(iid["Delta"])  # Right-clicking inside the selection keeps it.
        self.assertTrue(menu["Assign 2 rules to this client…"][1])
        self.assertFalse(menu["Preview and deploy…"][1])  # Previews run one rule at a time.
        with patch("sentinel_app.drift_page.AssignmentDialog") as dialog: self.page.action_button.invoke()
        args, kwargs = dialog.call_args
        self.assertEqual([rule["path"] for rule in args[2]], ["rules/sentinel/d.yml", "rules/sentinel/e.yml"])
        self.assertEqual(kwargs, dict(preselect=("acme-primary",),
                                      enabled={"rules/sentinel/d.yml": True, "rules/sentinel/e.yml": False}))
        # Only rules with other kinds of drift selected: no step.
        self.page.tree.selection_set((iid["Bravo"], iid["Charlie"])); self.page.selected()
        self.assertFalse(self.page.actions.winfo_manager())
        self.assertFalse(self.menu(iid["Bravo"])["Assign to this client…"][1])

    def test_the_key_explains_every_wording_the_list_uses(self):
        keyed = {label for _, labels, *_ in drift_page.KEY for label in labels}
        wordings = {drift_page.drift_text(dict(kind=MISSING)),
                    drift_page.drift_text(dict(kind=LIVE_ONLY, rule={"path": "x"})),
                    drift_page.drift_text(dict(kind=LIVE_ONLY, rule=None)),
                    drift_page.drift_text(dict(kind=LIVE_ONLY, rule=None, live={"kind": "Fusion"})),
                    drift_page.drift_text(dict(kind=LIVE_ONLY, rule=None, retired={"id": A}))}
        self.assertEqual(drift_page.drift_text(dict(kind=LIVE_ONLY, rule=None, live={"kind": "Scheduled"})),
                         "Not in library")  # Made in the portal: no mark, and Add to library is offered.
        for fields in (["State"], ["Severity"], ["State", "Severity"]):
            wordings.add(drift_page.drift_text(dict(kind=DIFFERENT, differences=[(f, "a", "b") for f in fields])))
        self.assertEqual(wordings, keyed)
        self.connect(); self.open(); self.load_library()
        self.app.set_busy(True, immediate=True)
        try:
            self.assertEqual(str(self.page.key_button.cget("state")), "normal")  # It only explains the list.
        finally:
            self.app.set_busy(False)
        key = self.page.show_key(); self.root.update()
        self.assertEqual(key.window.title(), "Drift key")
        self.assertEqual([labels for labels, _ in key.labels], [labels for _, labels, *_ in drift_page.KEY])
        self.assertIn("Add to library…", key.labels[-1][1].cget("text"))
        key.ok_button.invoke(); self.root.update()
        self.assertFalse(key.window.winfo_exists())

    def test_the_key_wraps_its_text_to_the_width_it_is_given(self):
        # A narrow window or screen gives the dialog less than it asks for: its text wraps inside that.
        narrow = ui.px(560)
        with patch("sentinel_app.drift_page.kit.dialog_width", return_value=narrow):
            key = self.page.show_key(); self.root.update()
        labels, pending = [], [key.window]
        while pending:
            widget = pending.pop(); pending.extend(widget.winfo_children())
            if widget.winfo_class() == "TLabel" and str(widget.cget("wraplength")) not in ("", "0"):
                labels.append(int(str(widget.cget("wraplength"))))
        self.assertTrue(labels)
        self.assertTrue(all(0 < width <= narrow for width in labels), labels)
        key.window.destroy()

    def portal_rule(self):
        """A Scheduled rule live here that the library doesn't have, and Sentinel's record of it at the
        pipeline's API version."""
        record = test_live_rules.live(); record["name"] = F
        return live(F, "Foxtrot from the portal"), record

    def test_a_rule_not_in_the_library_is_added_through_the_rule_builder(self):
        summary, record = self.portal_rule()
        self.connect(RECORDS + [summary]); self.open(); self.load_library()
        iid = {self.page.entries[int(item)]["name"]: item for item in self.page.tree.get_children()}
        # A platform rule has no step, and says why.
        self.page.tree.selection_set(iid["Advanced multistage attack"]); self.page.selected()
        self.assertFalse(self.page.actions.winfo_manager())
        self.assertIn("Fusion rules have no query of their own", self.page.explanation.get())
        self.page.tree.selection_set(iid["Foxtrot from the portal"]); self.page.selected()
        self.assertEqual(self.page.action_button.cget("text"), "Add to library…")
        self.assertIn("Add to library opens it in the Rule builder", self.page.explanation.get())
        self.assertTrue(self.menu(iid["Foxtrot from the portal"])["Add to library…"][1])
        sync = lambda title, task, done, **kw: done(task())
        with patch("sentinel_app.drift_page.read_rule", return_value=record) as read, \
                patch.object(self.app, "work", side_effect=sync):
            self.page.action_button.invoke()
        session, workspace, rule_id, version = read.call_args.args
        self.assertEqual((rule_id, version, workspace["workspace_name"]), (F, rule_schema.API_VERSION, "law-example-sentinel"))
        # The real Rule builder opens on it, as a new rule that keeps the live rule ID.
        builder = self.app.rule_builder
        self.assertEqual(self.app.current_page(), "builder")
        self.assertEqual((builder.vars["id"].get(), builder.source), (F, None))
        self.assertTrue(builder.note.get().startswith("From law-example-sentinel: Foxtrot from the portal. "
                                                      "It matches the live rule exactly."))
        self.assertTrue(builder.note.get().endswith("Check it, then Submit for approval."))

    def test_a_rule_that_would_not_deploy_back_exactly_is_refused(self):
        summary, record = self.portal_rule()
        del record["properties"]["subTechniques"]  # As a newer API version returns it.
        self.connect(RECORDS + [summary]); self.open(); self.load_library()
        item = next(i for i in self.page.tree.get_children() if self.page.entries[int(i)]["name"] == "Foxtrot from the portal")
        sync = lambda title, task, done, **kw: done(task())
        with patch("sentinel_app.drift_page.read_rule", return_value=record), patch.object(self.app, "work", side_effect=sync), \
                patch("sentinel_app.drift_page.kit.alert") as alert, patch.object(self.app.rule_builder, "edit_rule") as edit:
            self.menu(item)["Add to library…"][0]()
        edit.assert_not_called()
        self.assertIn("can't be added to the library from here", alert.call_args.args[2])
        self.assertIn("properties.subTechniques: added by pipeline", alert.call_args.args[2])
        # A workspace changed since the rules were read: read them again first, and nothing is read now.
        self.app.workspace = dict(WORKSPACE, workspace_name="another-law")
        with patch("sentinel_app.drift_page.read_rule") as read, patch("sentinel_app.drift_page.kit.alert") as alert:
            self.menu(item)["Add to library…"][0]()
        read.assert_not_called(); self.assertIn("Select Refresh", alert.call_args.args[2])

    def test_view_and_split_are_remembered_and_search_has_its_shortcut(self):
        self.connect(); self.root.deiconify(); self.root.geometry("1300x820"); self.open()
        self.app.focus_search(); self.root.update()
        self.assertEqual(str(self.root.focus_get()), str(self.page.search_entry))
        self.app.save_state()
        state = json.loads((self.data / "ui-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["rule_view"], "drift"); self.assertIsInstance(state["drift_split"], float)
        self.close(self.root); self.start()
        self.assertEqual(self.app.rule_view.get(), "drift")


if __name__ == "__main__":
    unittest.main()
