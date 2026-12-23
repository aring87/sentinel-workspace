"""The Audit tab and its Log sources audit: offline, with a recorded Azure CLI session and in-memory fakes only."""
import csv
import json
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sentinel_app import audit_page, desktop_app as ui, desktop_backend as backend, log_sources, rule_tuning
from sentinel_app.fleet_drift import workspace_of
from sentinel_app.desktop_backend import Stop
from sentinel_app.query_runner import QueryFailed
from test_query_runner import DENIED, FakeSession
from test_rule_drift import library

COLUMNS = [{"name": name, "type": kind} for name, kind in
           (("Kind", "string"), ("Name", "string"), ("LastSeen", "datetime"), ("MB", "real"), ("Hosts", "long"))]
ROWS = [["table", "SigninLogs", "2026-12-01T16:00:00Z", 12.5, None],
        ["table", "SecurityEvent", "2026-12-01T17:00:00Z", 480.25, None],
        ["table", "Heartbeat", "2026-12-01T17:00:00Z", 0.04, None],
        ["agents", "Windows", None, None, 14], ["agents", "Linux", None, None, 2],
        ["not_sending", "Windows", None, None, 13]]


def answer(rows=ROWS, columns=COLUMNS):
    return {"tables": [{"name": "PrimaryResult", "columns": columns, "rows": rows}]}


def target(snapshot, name="acme-primary"):
    return next(client for client in snapshot["clients"] if client["target"] == name)


class LogSourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.snapshot = library()

    def test_reads_the_target_workspace_by_its_id_over_seven_days(self):
        session = FakeSession(self.temp.name, answer())
        result = log_sources.read_sources(session, target(self.snapshot))
        workspace = target(self.snapshot)["raw"]["azure"]["workspace_id"].lower()
        call = session.calls[-1]
        self.assertEqual(call[:5], ("rest", "--method", "post", "--url",
                                    "https://api.loganalytics.io/v1/workspaces/" + workspace + "/query"))
        body, sent = session.bodies[0]
        self.assertEqual(sent, {"query": log_sources.QUERY, "timespan": "P7D"})
        self.assertFalse(body.exists())  # The request body file is removed.
        self.assertEqual([t["name"] for t in result["tables"]], ["SecurityEvent", "SigninLogs", "Heartbeat"])  # Largest first.
        self.assertEqual((result["windows"], result["linux"], result["not_sending"]), (14, 2, 13))
        self.assertEqual((result["target"], result["workspace"]), ("acme-primary", "law-acme"))

    def test_missing_tables_are_skipped_in_the_query_itself(self):
        # Heartbeat and SecurityEvent may not exist in a workspace: each is read through union isfuzzy=true.
        self.assertEqual(log_sources.QUERY.count("union isfuzzy=true"), 2)
        self.assertIn('OSType == "Windows"', log_sources.QUERY)

    def test_no_agents_and_no_tables_read_as_zero(self):
        result = log_sources.parse([c["name"] for c in COLUMNS], [["not_sending", "Windows", "", "", "0"]])
        self.assertEqual(result, dict(tables=[], windows=0, linux=0, not_sending=0))

    def test_failures_say_what_went_wrong(self):
        with self.assertRaises(QueryFailed) as caught:
            log_sources.read_sources(FakeSession(self.temp.name, Stop(DENIED)), target(self.snapshot))
        self.assertEqual(caught.exception.problem, "Test query access denied")
        with self.assertRaisesRegex(Stop, "Azure public cloud"):
            log_sources.read_sources(FakeSession(self.temp.name, answer(), cloud="AzureUSGovernment"), target(self.snapshot))
        with self.assertRaisesRegex(Stop, "columns this audit doesn't know"):
            log_sources.read_sources(FakeSession(self.temp.name, answer(columns=COLUMNS[:4], rows=[])), target(self.snapshot))
        broken = dict(target(self.snapshot), raw=dict(target(self.snapshot)["raw"], azure={}))
        with self.assertRaises(Stop): log_sources.read_sources(FakeSession(self.temp.name, answer()), broken)

    def test_csv_lists_each_table(self):
        result = log_sources.read_sources(FakeSession(self.temp.name, answer()), target(self.snapshot))
        path = Path(self.temp.name) / "sources.csv"
        log_sources.write_csv(path, result)
        lines = list(csv.reader(path.open(encoding="utf-8")))
        self.assertEqual(lines[0], ["Client target", "Client", "Table", "Last data (UTC)", "MB in the last 7 days", "Connectors"])
        self.assertEqual(lines[1], ["acme-primary", "acme", "SecurityEvent", "2026-12-01T17:00:00Z", "480.25", ""])
        self.assertEqual(len(lines), 4)


class AuditPageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        data = Path(self.temp.name)
        for p in (patch.object(ui, "DATA", data), patch.object(backend, "DATA", data),
                  patch.object(ui, "create_handoff", return_value=None),
                  patch.object(log_sources, "read_sources", side_effect=AssertionError("Azure read")),
                  patch.object(audit_page, "read_sources", side_effect=AssertionError("Azure read"))):
            p.start(); self.addCleanup(p.stop)
        self.root = tk.Tk(); self.root.withdraw(); self.app = ui.App(self.root); self.root.update()
        self.page = self.app.audit_page
        self.addCleanup(self.close)

    def close(self):
        try:
            for timer in self.root.tk.call("after", "info"): self.root.after_cancel(timer)
            self.root.destroy()
        except tk.TclError:
            pass

    def open(self, signed_in=True):
        if signed_in: self.app.session = object()
        self.app.catalog_page.snapshot = library(); self.app.catalog_page.render()
        self.app.show_page("audit"); self.root.update()

    def rows(self):
        return [self.page.tree.item(item, "values") for item in self.page.tree.get_children()]

    def run_audit(self, result=None):
        result = result or dict(log_sources.parse([c["name"] for c in COLUMNS], [[str(v) if v is not None else "" for v in row]
                                                                                for row in ROWS]),
                                target="acme-primary", client="acme", workspace="law-acme", partial=None, connectors=[], connectors_problem="")
        with patch.object(audit_page, "read_sources", return_value=result) as read, \
             patch.object(self.app, "work", side_effect=lambda title, task, done, **kw: done(task())):
            self.page.run()
        return read

    def test_is_the_fifth_tab_with_ctrl_5(self):
        self.assertEqual(ui.PAGES.index("audit"), 4)
        self.assertTrue(self.root.bind("<Control-Key-5>"))  # A synthetic key press needs window focus; check the binding.
        self.app.show_page("audit"); self.root.update()
        self.assertEqual(self.app.current_page(), "audit")
        self.assertEqual(self.app.page_title.get(), "Audit")

    def test_lists_the_library_clients_and_runs_the_chosen_audit(self):
        self.open()
        self.assertEqual(list(self.page.client_box.cget("values")), ["acme-primary", "bluesage-primary"])
        self.assertEqual(str(self.page.run_button.cget("state")), "disabled")  # No client chosen yet.
        self.page.client.set("acme-primary"); self.page.client_chosen()
        self.assertEqual(str(self.page.run_button.cget("state")), "normal")
        read = self.run_audit()
        self.assertEqual(read.call_args.args[1]["target"], "acme-primary")
        self.assertEqual([row[0] for row in self.rows()], ["SecurityEvent", "SigninLogs", "Heartbeat"])
        self.assertEqual(self.rows()[2][2], "<0.1")
        self.assertEqual(self.page.agents.get(),
                         "Windows agents online: 14 (13 not sending Security Events)  ·  Linux agents online: 2")
        self.assertIn("3 tables with data in the last 7 days", self.page.summary.get())
        self.page.search.set("sign"); self.page.render()
        self.assertEqual([row[0] for row in self.rows()], ["SigninLogs"])
        # Another client: the last result isn't shown as theirs.
        self.page.client.set("bluesage-primary"); self.page.client_chosen()
        self.assertEqual(self.rows(), []); self.assertEqual(self.page.agents.get(), "")
        self.assertEqual(str(self.page.save_button.cget("state")), "disabled")

    def test_save_writes_the_shown_result(self):
        self.open(); self.page.client.set("acme-primary"); self.page.client_chosen(); self.run_audit()
        path = Path(self.temp.name) / "out.csv"
        with patch.object(audit_page.filedialog, "asksaveasfilename", return_value=str(path)):
            self.page.save()
        self.assertEqual(len(list(csv.reader(path.open(encoding="utf-8")))), 4)

    def test_says_what_is_missing_before_an_audit_can_run(self):
        self.app.show_page("audit"); self.root.update()
        self.assertIn("Load the rule library", self.page.empty.text.get())
        self.open(signed_in=False)
        self.assertIn("Sign in on Connect", self.page.empty.text.get())
        self.app.session = object(); self.page.update()
        self.app.session = None; self.page.client.set("acme-primary"); self.page.client_chosen()
        self.assertEqual(str(self.page.run_button.cget("state")), "disabled")

    def test_clients_reached_through_lighthouse_can_be_audited_without_a_library(self):
        found = [dict(name="Azure subscription 1", subscription="Azure subscription 1", workspace="law-" + name, sentinel=True,
                      workspace_id=f"{name * 8}-0000-4000-8000-000000000000", subscription_id="sub-" + name, resource_group="rg", tenant_id="t")
                 for name in "ab"]
        session = SimpleNamespace(signed_in=True, account={"user": {"name": "ann@example.com"}}, cloud="AzureCloud",
                                  refresh_subscriptions=lambda: [dict(id="sub-a", name="A")])
        with patch.object(rule_tuning, "find_clients", return_value=found) as find:
            self.app.session = session; self.app.show_page("audit")
            for _ in range(500):
                self.root.update(); time.sleep(0.01)
                if self.page.targets and not self.app.busy: break
            self.app.show_page("connect"); self.app.show_page("audit"); self.root.update()
        self.assertEqual(find.call_count, 1)  # Once for each sign-in, whichever page asks.
        names = ["law-a / Azure subscription 1", "law-b / Azure subscription 1"]
        self.assertEqual(list(self.page.client_box.cget("values")), names)
        self.page.client.set(names[1]); self.page.client_chosen()
        self.assertEqual(str(self.page.run_button.cget("state")), "normal")
        target = self.run_audit().call_args.args[1]
        self.assertEqual(target["raw"]["azure"]["workspace_id"], found[1]["workspace_id"])
        self.assertTrue(workspace_of(target)["resource_id"].endswith("/subscriptions/sub-b/resourceGroups/rg/providers/Microsoft."
                                                                    "OperationalInsights/workspaces/law-b"))

    def test_connectors_are_a_list_of_their_own_and_are_saved_from_it(self):
        self.open(); self.page.client.set("acme-primary"); self.page.client_chosen()
        row = lambda name, status, **found: dict(dict(name=name, publisher="Microsoft", status=status, last="", receiving=[], silent=[], unsure=[], tables=[]), **found)
        tables = [dict(name="SigninLogs", last_seen="2026-12-01T16:00:00Z", mb=12.5, connectors=["Microsoft Entra ID"])]
        result = dict(tables=tables, windows=0, linux=0, not_sending=0, target="acme-primary", client="acme", workspace="law-acme", partial=None,
                      connectors=[row("Microsoft Entra ID", "Receiving data", last="2026-12-01T16:00:00Z", receiving=["SigninLogs"], silent=["AuditLogs"]),
                                  row("Okta", "No data", silent=["Okta_CL"])], connectors_problem="")
        self.run_audit(result)
        self.assertEqual(self.rows()[0][3], "Microsoft Entra ID")
        self.assertIn("1 of 2 connectors receiving data", self.page.summary.get())
        self.page.view.set("connectors")
        self.assertEqual([values[:2] for values in self.rows()], [("Microsoft Entra ID", "Receiving data"), ("Okta", "No data")])
        self.assertEqual(self.rows()[0][3:], ("SigninLogs", "AuditLogs"))
        self.page.search.set("okta"); self.page.render_soon.flush(); self.assertEqual(len(self.rows()), 1)
        path = Path(self.temp.name) / "out.csv"
        with patch.object(audit_page.filedialog, "asksaveasfilename", return_value=str(path)): self.page.save()
        saved = list(csv.reader(path.open(encoding="utf-8")))
        self.assertEqual([line[2:5] for line in saved[1:]], [["Microsoft Entra ID", "Microsoft", "Receiving data"], ["Okta", "Microsoft", "No data"]])
        self.page.search.set(""); self.run_audit(dict(result, connectors=[], connectors_problem="No access."))
        self.assertIn("No access.", self.page.empty.text.get()); self.assertIn("connectors couldn't be read", self.page.summary.get())
        self.page.view.set("tables"); self.assertEqual(len(self.rows()), 1)  # They are worth having without the connectors.


if __name__ == "__main__":
    unittest.main()
