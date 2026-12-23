"""Every client's alerts by title, and running a hunt from one of them."""
import json
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import test_hunts
import test_live_rules
import test_rule_drift
from sentinel_app import alerts, alerts_page, hunts, kql_parser, log_analytics
from sentinel_app import client_query as fleet
from sentinel_app import desktop_app as ui
from sentinel_app.desktop_backend import Stop
from sentinel_app.paths import HUNTS
from test_client_query import Offline, client_file, library, table
from test_kql_parser import quiet
from test_query_runner import DENIED
from roomy_screen import roomy_window

COLUMNS = ["Title", "Alerts", "FirstSeen", "LastSeen", "Severity", "Products", "Accounts", "Addresses", "Domains", "Hashes", "Rules"]
RULE, OTHER = "aaaaaaaa-0000-4000-8000-000000000001", "aaaaaaaa-0000-4000-8000-000000000002"
ROLE, INBOX = "User added to privileged role", "Suspicious inbox rule"


def setUpModule():
    unittest.addModuleCleanup(quiet)


def row(title, count=1, severity=2, accounts=(), addresses=(), domains=(), hashes=(), hours=1, rules=()):
    """One title at one client, as Log Analytics sends it: dynamic columns are JSON text, or null when nothing was joined."""
    last = datetime.now(timezone.utc) - timedelta(hours=hours)
    stamp = lambda time: time.strftime("%Y-%m-%dT%H:%M:%S.1234567Z")
    return [title, count, stamp(last - timedelta(hours=1)), stamp(last), severity, '["Microsoft Entra ID Protection"]'] + [
        json.dumps(values) if values else None for values in (list(accounts), list(addresses), list(domains), list(hashes), list(rules))]


class Alerting(test_hunts.Estate):
    """``titles`` holds {client: rows, or the Stop it answers with}; every other query goes to Estate."""

    titles = {}

    def send(self, url, token, payload, timeout):
        if payload["query"].startswith("let Latest"):
            name = next(name for workspace, name in self.ids.items() if workspace in url)
            with self.lock: self.queries.append((name, "alerts", payload))
            answer = self.titles.get(name, [])
            return (400, {}, str(answer)) if isinstance(answer, Stop) else (200, {}, json.dumps(table(COLUMNS, answer)))
        return super().send(url, token, payload, timeout)


class GroupTests(Offline):
    def read(self, titles, names="abc", sends=None):
        self.azure = Alerting(self.temp.name, sends=sends); self.azure.titles = titles
        rows = {row["target"][0]: row for row in fleet.roster(library())}
        return alerts.read(self.azure, [rows[name] for name in names], 86400)

    def test_the_query_is_one_microsofts_parser_accepts(self):
        self.assertEqual([str(issue) for issue in kql_parser.check(fleet.prepared(alerts.QUERY, alerts.LIMIT)).issues], [])
        self.assertIn(alerts.LIMIT, fleet.ROW_LIMITS)

    def test_the_same_title_is_one_line_and_the_one_at_most_clients_is_first(self):
        found = alerts.group(self.read(dict(a=[row(ROLE, 2, 3), row("Only here", 90)], b=[row(ROLE.upper(), 3, 1, hours=0)], c=[])))
        self.assertEqual([(alert["title"], alert["alerts"], alert["severity"], len(alert["clients"])) for alert in found],
                         [(ROLE, 5, 3, 2), ("Only here", 90, 2, 1)])
        self.assertEqual(found[0]["clients"], {"a-primary": 2, "b-primary": 3})
        self.assertGreater(found[0]["last"], found[0]["first"]); self.assertEqual(found[0]["products"], ["Microsoft Entra ID Protection"])

    def test_no_alerts_is_told_from_sending_none_and_from_no_access(self):
        found = self.read(dict(a=[row(ROLE)], c=Stop(DENIED)), "abcd", sends=dict(b=["SigninLogs"]))
        self.assertEqual({target[0]: result["kind"] for target, result in found.items()},
                         dict(a=hunts.HITS, b=hunts.NO_DATA, c=fleet.FAILED, d=fleet.SKIPPED))
        self.assertEqual(self.read({}, "a")["a-primary"]["kind"], hunts.CLEAN)

    def test_131_workspaces_under_one_subscription_name_all_keep_their_alerts(self):
        names = [f"client-{number:03d}" for number in range(131)]
        ids = {name: f"{number:08x}-0000-0000-0000-000000000000" for number, name in enumerate(names, 1)}  # All zeros is no ID.
        rows = fleet.delegated([dict(name="Azure subscription 1", subscription="Azure subscription 1", workspace="law-sentinel", sentinel=True,
                                     workspace_id=ids[name]) for name in names], [])
        azure = Alerting(self.temp.name, ids=ids); azure.titles = {name: [row("Alert at " + name)] for name in names}
        with patch.object(log_analytics.Pace, "delay", return_value=0), \
                patch.object(log_analytics.LogAnalytics.__init__, "__defaults__", (None, None, azure.send)):
            found = alerts.read(azure, rows, 86400)
        self.assertEqual((len(found), len(azure.asked("alerts"))), (131, 131))
        self.assertEqual({alert["title"] for alert in alerts.group(found)}, {"Alert at " + name for name in names})

    def test_only_what_a_hunt_can_take_is_kept_and_the_rest_is_said(self):
        alert, = alerts.group(self.read(dict(a=[row(ROLE, accounts=["Ann@Example.com", "svc-backup"], addresses=["203.0.113.7", "x"],
                                                    domains=["https://evil.example.com/a?b", "10.0.0.1"], hashes=["A" * 64])],
                                             b=[row(ROLE, accounts=["ann@example.com", "bob@example.org"])])))
        self.assertEqual((alert["user"], alert["unnamed"]), (["ann@example.com", "bob@example.org"], ["svc-backup"]))
        self.assertEqual((alert["ip"], alert["domain"], alert["hash"]), (["203.0.113.7"], ["evil.example.com"], ["a" * 64]))


class FillTests(unittest.TestCase):
    def setUp(self):
        self.hunts = {hunt["name"]: hunt for hunt in hunts.load(HUNTS, "none")[0]}
        self.alert = dict(title='Odd "title", with; marks', user=["a@b.com", "c@d.com"], ip=["1.1.1.1"], domain=[], hash=[])

    def test_an_alert_fills_every_hunt_that_comes_with_the_app(self):
        typed = {name: alerts.fill(hunt, self.alert) for name, hunt in self.hunts.items()}
        self.assertEqual(typed["Same alert across clients"], dict(alert=self.alert["title"]))
        self.assertEqual(typed["Compromised account"], dict(accounts="a@b.com, c@d.com"))
        self.assertEqual(typed["IP, domain and file hash sweep"], dict(ips="1.1.1.1"))
        for name, hunt in self.hunts.items():
            jobs, _, values = hunts.fill(hunt, typed[name]); self.assertTrue(jobs)
            for job in jobs: self.assertEqual(kql_parser.check(job["text"]).errors, [], job["name"])
        kql = hunts.fill(self.hunts["Same alert across clients"], typed["Same alert across clients"])[0][0]["text"]
        self.assertTrue(kql.startswith('let alert = "Odd \\"title\\", with; marks"; '))

    def test_the_privileged_hunt_runs_whole_with_and_without_accounts(self):
        hunt = self.hunts["Privileged role and sign-in method changes"]
        for typed in ({}, dict(accounts="a@b.com")):
            jobs, left_out, _ = hunts.fill(hunt, typed); self.assertEqual((len(jobs), left_out), (7, []))
        self.assertTrue(hunts.fill(hunt, {})[0][0]["text"].startswith("let accounts = dynamic([]); AuditLogs"))

    def test_the_new_privileged_user_hunt_takes_both_accounts_and_the_address(self):
        hunt = self.hunts["New user assigned to privileged role"]
        typed = alerts.fill(hunt, self.alert); self.assertEqual(typed, dict(accounts="a@b.com, c@d.com", addresses="1.1.1.1"))
        jobs, left_out, _ = hunts.fill(hunt, typed); self.assertEqual((len(jobs), left_out), (11, []))
        only = lambda **typed: [job["name"] for job in hunts.fill(hunt, typed)[0]]
        self.assertEqual(only(), ["Roles given and how"])  # An alert that names only an app still shows the role.
        self.assertEqual(only(addresses="1.1.1.1"), ["Roles given and how", "Other accounts from the address"])

    def test_the_url_click_hunt_takes_who_clicked_and_where_the_link_goes(self):
        hunt = self.hunts["Malicious URL click"]
        typed = alerts.fill(hunt, dict(self.alert, domain=["login.bad.example"]))
        self.assertEqual(typed, dict(accounts="a@b.com, c@d.com", domains="login.bad.example"))
        jobs, left_out, _ = hunts.fill(hunt, typed); self.assertEqual((len(jobs), left_out), (13, []))
        only = lambda **typed: [job["name"] for job in hunts.fill(hunt, typed)[0]]
        for typed in (dict(accounts="a@b.com"), dict(domains="login.bad.example")):  # Either is enough for the first two.
            self.assertEqual(only(**typed)[:2], ["Clicks on the link", "Emails with the link"])
        self.assertNotIn("Sign-ins by address", only(domains="login.bad.example"))
        for typed in (dict(accounts="a@b.com"), dict(domains="login.bad.example")):
            for job in hunts.fill(hunt, typed)[0]: self.assertEqual(kql_parser.check(job["text"]).errors, [], job["name"])

    def test_the_sign_in_hunts_run_on_what_their_alerts_name(self):
        """The spray rule names only addresses, and the methods rule may name only who made the change."""
        both = dict(accounts="a@b.com, c@d.com", addresses="1.1.1.1")
        for name, count, by_address, empty in (
                ("Authentication methods changed for privileged account", 11, ["Sign-in methods changed", "Risk found by Entra ID", "Other accounts from the address"],
                 ["Sign-in methods changed"]),
                ("Password spray", 13, ["Passwords that worked", "The attempts from the addresses", "Accounts tried", "Every address that sprayed",
                                        "Sprays spread over many addresses", "Attempts through AD FS", "Old protocols that skip MFA", "Risk found by Entra ID",
                                        "Microsoft 365 use from the addresses", "Other alerts"], ["Every address that sprayed", "Sprays spread over many addresses"]),
                ("Unfamiliar sign-in properties", 13, ["The flagged sign-ins", "Risk found by Entra ID", "Other accounts from the address",
                                                      "Microsoft 365 use from the address", "Other alerts"], [])):
            with self.subTest(name):
                hunt = self.hunts[name]; self.assertEqual(alerts.fill(hunt, self.alert), both)
                jobs, left_out, _ = hunts.fill(hunt, both); self.assertEqual((len(jobs), left_out), (count, []))
                jobs = hunts.fill(hunt, dict(addresses="1.1.1.1"))[0]; self.assertEqual([job["name"] for job in jobs], by_address)
                if empty: self.assertEqual([job["name"] for job in hunts.fill(hunt, {})[0]], empty)
                for typed in (dict(addresses="1.1.1.1"), dict(accounts="a@b.com")):
                    for job in hunts.fill(hunt, typed)[0]: self.assertEqual(kql_parser.check(job["text"]).errors, [], job["name"])

    def test_an_input_for_one_value_is_left_when_the_alert_names_several(self):
        hunt = dict(inputs=dict(who=dict(type="user"), ip=dict(type="ip"), note=dict(type="text")))
        self.assertEqual(alerts.fill(hunt, self.alert), dict(ip="1.1.1.1"))

    def test_the_hunt_made_for_the_alert_is_offered(self):
        name = lambda title: (alerts.suggest(self.hunts.values(), dict(title=title)) or {"name": None})["name"]
        self.assertEqual(name(ROLE), "Privileged role and sign-in method changes"); self.assertEqual(name(INBOX), "Suspicious inbox rules")
        for title in ("New User Assigned to Privileged Role", "User Assigned New Privileged Role"):
            self.assertEqual(name(title), "New user assigned to privileged role")
        for title in ("A potentially malicious URL click was detected", "A user clicked through to a potentially malicious URL"):
            self.assertEqual(name(title), "Malicious URL click")
        self.assertEqual(name("Email messages containing malicious URL removed after delivery"), "IP, domain and file hash sweep")
        for title in ("Authentication Methods Changed for Privileged Account", "Authentication Method Changed for Privileged Account"):
            self.assertEqual(name(title), "Authentication methods changed for privileged account")
        for title in ("Password Spray", "Password spray attack against Microsoft Entra ID application", "Password spray attack against ADFSSignInLogs",
                      "Successful AWS Console Login from IP Address Observed Conducting Password Spray"):
            self.assertEqual(name(title), "Password spray")
        for title in ("Unfamiliar sign-in properties", "Correlate Unfamiliar sign-in properties & atypical travel alerts"):
            self.assertEqual(name(title), "Unfamiliar sign-in properties")
        self.assertEqual(name("Brute force attack against a password"), "Compromised account")
        self.assertEqual(name("MFA disabled for a user"), "Privileged role and sign-in method changes")
        self.assertEqual(name("Impossible travel activity"), "Compromised account")
        self.assertIsNone(name("Because of a controller"))  # Neither BEC nor role.


class PageTests(test_hunts.PageTests):
    """Hunts' own page tests aren't repeated: only what they set up is used."""

    def open(self, titles=None, finds=None, sends=None):
        self.app.session = self.azure = Alerting(self.temp.name, finds, sends); self.azure.titles = titles or {}
        self.app.catalog_page.snapshot = library(); self.app.catalog_page.render()
        self.view = self.page.alerts
        self.app.show_page("query"); self.settle()

    def settle(self):
        super().settle(); super().settle()  # Finding the clients, then reading their alerts.

    def pick(self, title):
        item = next(item for item, alert in self.view.rows.items() if alert["title"] == title)
        self.view.tree.selection_set(item); self.root.update()

    def listed(self):
        return [self.view.tree.full_values(item)[:4] for item in self.view.tree.get_children()]

    def test_opening_the_page_lists_every_clients_alerts_once(self):
        self.open(dict(a=[row(ROLE, 2, 3)], b=[row(ROLE, 1, 3), row(INBOX)]))
        self.assertEqual(self.listed(), [(ROLE, "High", "2", "3"), (INBOX, "Medium", "1", "1")])
        self.assertEqual(sorted(self.azure.asked("alerts")), list("abc"))
        self.assertIn("4 alerts at 2 of 5 clients  ·  1 with none", self.view.summary.whole)
        self.assertEqual([self.page.status(self.page.targets[name + "-primary"])[0] for name in "abc"], ["2 alerts", "2 alerts", "No alerts"])
        self.app.show_page("connect"); self.app.show_page("query"); self.settle()
        self.assertEqual(len(self.azure.asked("alerts")), 3)  # Not again by itself.
        self.page.refresh(); self.settle(); self.assertEqual(len(self.azure.asked("alerts")), 6)

    def test_one_click_ticks_the_clients_and_one_more_runs_the_hunt_filled_in(self):
        self.open(dict(a=[row(ROLE, accounts=["ann@a.com"])], b=[row(ROLE, accounts=["bob@b.com"])], c=[row(INBOX)]),
                  {("a", "AuditLogs"): table(["Actor"], [["ann@a.com"]])})
        self.assertEqual(str(self.page.run_button.cget("state")), "disabled")
        self.pick(ROLE)
        self.assertEqual(self.page.selected, {"a-primary", "b-primary"}); self.assertEqual(self.page.visible[self.page.clients.get_children()[1]], "b-primary")
        self.assertEqual(self.page.run_button.cget("text"), "Run hunt on 2 clients")
        self.assertEqual(self.view.hunt()["name"], "Privileged role and sign-in method changes")
        self.assertEqual(self.view.fills.whole, "Fills in Accounts: ann@a.com, bob@b.com")
        self.page.run_button.invoke(); self.settle()
        hunt = self.page.hunt
        self.assertEqual((self.page.mode.get(), hunt.fields["accounts"][0].get()), ("hunt", "ann@a.com, bob@b.com"))
        self.assertTrue(hunt.finished); self.assertEqual({name for name, read, _ in self.azure.queries if read == "AuditLogs"}, set("ab"))
        self.assertEqual(hunt.hit_targets(), {"a-primary"}); self.assertEqual(hunt.range.get(), "Last 7 days")
        self.page.mode.set("alerts"); self.assertEqual(len(self.listed()), 2); self.assertEqual(self.view.chosen["title"], ROLE)

    def test_the_last_alerts_values_are_not_left_in_the_hunt(self):
        self.open(dict(a=[row(ROLE, accounts=["ann@a.com"]), row("Role: nobody named")]))
        self.pick(ROLE); self.page.run(); self.settle(); self.page.mode.set("alerts"); self.settle()
        self.pick("Role: nobody named"); self.assertIn("looks at everything", self.view.fills.whole)
        self.page.run(); self.settle(); self.assertEqual(self.page.hunt.ran["values"], dict(accounts=[]))

    def test_a_hunt_that_needs_what_the_alert_lacks_asks_for_it_and_sends_nothing(self):
        self.open(dict(a=[row(ROLE, accounts=["svc-backup"])])); self.pick(ROLE)
        self.view.hunt_name.set("Compromised account"); self.view.pick_hunt()
        self.assertIn("You'll be asked for Accounts.", self.view.fills.whole); self.assertIn("svc-backup", self.view.fills.whole)
        before = len(self.azure.queries); self.page.run(); self.settle()
        self.assertEqual(self.page.mode.get(), "hunt"); self.assertIn("Fill in Accounts", self.page.hunt.about.whole)
        self.assertEqual(len(self.azure.queries), before)

    def test_right_click_runs_any_hunt_and_a_longer_range_is_kept(self):
        self.open(dict(b=[row(INBOX)])); self.view.range.set("Last 30 days"); self.view.load(); self.settle(); self.pick(INBOX)
        entry = next(entry for entry in self.view.menu(None) if entry and "Privileged" in entry[0]); entry[1](); self.settle()
        self.assertEqual((self.page.hunt.hunt["name"], self.page.hunt.range.get()), ("Privileged role and sign-in method changes", "Last 30 days"))

    def edit(self, titles, rules=None, live=None, ticked=None):
        """Pick ROLE and choose Edit rule: the menu entry, and what reached the Rule builder."""
        self.open(titles); files = {f"rules/sentinel/{index}.yml": test_rule_drift.rule_file(rule_id, name, "High") for index, (rule_id, name) in enumerate(rules or [])}
        clients = library(**{name: client_file(name, resource_group="rg") for name in "abc"})
        self.app.catalog_page.snapshot = clients if not files else dict(clients, rules=test_rule_drift.catalog(files, "synthetic", "one")["rules"])
        self.page.update(); self.pick(ROLE)
        if ticked: self.page.selected = ticked
        entry = self.view.menu(None)[0]
        with patch.object(alerts_page, "read_client_rule", side_effect=live or AssertionError("read a client")) as self.read, \
                patch.object(self.app.rule_builder, "edit_rule", return_value=True) as opened, patch.object(alerts_page.kit, "alert") as self.told:
            if entry[2]: entry[1](); self.settle()
        return entry, opened

    def test_edit_rule_opens_the_librarys_file_by_the_rules_id(self):
        entry, opened = self.edit(dict(a=[row(ROLE, rules=[RULE.upper()])], b=[row(ROLE, rules=[RULE])], c=[row(ROLE, rules=[OTHER])]), [(RULE, "Another title")])
        self.assertEqual((entry[0], entry[2]), ("Edit rule", True))
        self.assertEqual(opened.call_args.args[0]["id"], RULE); self.assertIn("1 client with this alert has a rule of their own", opened.call_args.kwargs["note"])
        self.assertEqual(self.app.current_page(), "builder"); self.read.assert_not_called()

    def test_edit_rule_reads_the_clients_own_rule_when_the_library_lacks_it(self):
        live = lambda session, workspace, rule_id, version: dict(test_live_rules.live(test_live_rules.library_rule(id=rule_id)), name=rule_id)
        _, opened = self.edit(dict(a=[row(ROLE, rules=[RULE])], b=[row(ROLE, 5, rules=[RULE])], c=[row(ROLE, rules=[OTHER])]), live=live)
        self.assertEqual((self.read.call_args.args[1]["workspace_name"], self.read.call_args.args[2]), ("law-b", RULE))  # Most alerts.
        self.assertEqual(opened.call_args.args[0]["id"], RULE); self.assertIsNone(opened.call_args.kwargs["source"])
        note = opened.call_args.kwargs["note"]; self.assertIn("Read from b-primary", note); self.assertIn("1 other client with this alert has another copy", note)

    def test_edit_rule_takes_the_copy_of_the_client_ticked(self):
        live = lambda session, workspace, rule_id, version: dict(test_live_rules.live(test_live_rules.library_rule(id=rule_id)), name=rule_id)
        self.edit(dict(a=[row(ROLE, rules=[RULE])], b=[row(ROLE, rules=[RULE])], c=[row(ROLE, rules=[OTHER])]), live=live, ticked={"c-primary"})
        self.assertEqual(self.read.call_args.args[2], OTHER)

    def test_edit_rule_is_off_for_alerts_no_sentinel_rule_raised_and_says_why_one_cannot_be_edited(self):
        entry, opened = self.edit(dict(a=[row(ROLE)]))
        self.assertEqual((entry[0], entry[2]), ("Edit rule (not raised by a Sentinel rule)", False)); opened.assert_not_called()
        _, opened = self.edit(dict(a=[row(ROLE, rules=[RULE])]), live=lambda *args: dict(kind="Fusion", name=RULE, properties={}))
        opened.assert_not_called(); self.assertIn("Fusion rules have no query", self.told.call_args.args[2])

    def test_filters_search_and_sorting(self):
        self.open(dict(a=[row(ROLE, 1, 3), row(INBOX, 7, 1, accounts=["zed@a.com"])], b=[row(ROLE, 1, 3)]))
        self.view.filter.set("several"); self.assertEqual([title for title, *_ in self.listed()], [ROLE])
        self.view.filter.set("all"); self.view.search.set("zed@"); self.view.filtering.flush(); self.assertEqual([title for title, *_ in self.listed()], [INBOX])
        self.view.search.set("nothing"); self.view.filtering.flush(); self.assertEqual(self.listed(), [])
        self.view.search.set(""); self.view.filtering.flush(); self.view.tree.toggle_sort("alerts"); self.view.tree.toggle_sort("alerts")
        self.assertEqual([title for title, *_ in self.listed()], [INBOX, ROLE])

    def test_cancel_keeps_the_answers_in_and_signing_out_clears_them(self):
        hold = threading.Event(); self.addCleanup(hold.set); send = Alerting.send
        def slow(azure, url, token, payload, timeout):
            if azure.ids[url.split("/workspaces/")[1].split("/")[0]] != "a": hold.wait(20)
            return send(azure, url, token, payload, timeout)
        with patch.object(Alerting, "send", slow):
            self.app.session = self.azure = Alerting(self.temp.name); self.azure.titles = dict(a=[row(ROLE)])
            self.app.catalog_page.snapshot = library(); self.app.catalog_page.render(); self.view = self.page.alerts; self.app.show_page("query")
            for _ in range(1500):
                self.root.update(); time.sleep(0.01)
                if "a-primary" in self.view.states: break
            self.page.stop(); self.settle()
        self.assertEqual([title for title, *_ in self.listed()], [ROLE]); self.assertIn("2 not read", self.view.summary.whole)
        self.app.session = None; self.app.sync_busy(); self.assertEqual((self.listed(), self.view.found), ([], []))

    def test_a_hundred_and_seventeen_clients(self):
        names = [f"client-{number:03d}" for number in range(117)]
        ids = {name: f"{number:08d}-2222-4222-8222-222222222222" for number, name in enumerate(names)}
        azure = Alerting(self.temp.name, ids=ids); azure.titles = {name: [row(ROLE, accounts=[f"admin@{name}.com"])] for name in names[::13]}
        clients = [dict(target=name, client=name, workspace="law", workspace_id=ids[name], enabled=True, blocked="", why="", note="") for name in names]
        with patch.object(log_analytics.Pace, "delay", return_value=0), \
                patch.object(log_analytics.LogAnalytics.__init__, "__defaults__", (None, None, azure.send)):
            found, = alerts.group(alerts.read(azure, clients, 86400))
        self.assertEqual((len(found["clients"]), len(found["user"]), len(azure.asked("alerts"))), (9, 9, 117))

    def test_fits_the_smallest_window(self):
        self.root.deiconify(); roomy_window(self.root); self.root.geometry("%dx%d" % (ui.px(1120), ui.px(740))); self.root.update()
        self.open(dict(a=[row(ROLE, accounts=["ann@a.com"])], b=[row(ROLE)])); self.pick(ROLE)
        bottom = self.root.winfo_rooty() + self.root.winfo_height()
        for widget in (self.page.run_button, self.view.hunt_box, self.view.fills, self.view.refresh_button, self.view.range_box):
            self.assertTrue(widget.winfo_ismapped()); self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(), bottom)
        self.assertGreater(self.view.tree.winfo_height(), ui.px(180)); self.assertEqual(self.view.tree.xview(), (0.0, 1.0))


for name in dir(test_hunts.PageTests):  # Inherited for their setup alone.
    if name.startswith("test_") and name not in vars(PageTests): setattr(PageTests, name, None)

if __name__ == "__main__":
    unittest.main()
