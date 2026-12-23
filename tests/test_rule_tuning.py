"""Rule tuning: finding the clients, replaying a rule's schedule and counting its alerts, and the page. Offline: a fake
Azure CLI session and a fake Log Analytics; nothing signs in or calls Azure."""
import csv
import json
import re
import tempfile
import threading
import tkinter as tk
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sentinel_app import desktop_app as ui
from sentinel_app import rule_tuning as tuning
from sentinel_app.auth_recovery import AuthenticationRequired
from sentinel_app.desktop_backend import Stop
from sentinel_app.query_runner import QueryFailed
from roomy_screen import roomy_screen, roomy_window
from test_rule_drafts import valid_form

END = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
HOUR = 3600
IDS = ["%08d-1111-4111-8111-111111111111" % n for n in range(1, 5)]
SUBS = ["%08d-2222-4222-8222-222222222222" % n for n in range(1, 5)]
CLIENTS = [dict(name=name, workspace="law-" + name, workspace_id=IDS[n], subscription=name, sentinel=n < 3)
           for n, name in enumerate(("acme", "bluesage", "contoso", "spare"))]
QUERY = "SigninLogs\n| where TimeGenerated > ago(1h)"


def workspace_path(n):
    return f"/subscriptions/{SUBS[n]}/resourceGroups/rg/providers/Microsoft.OperationalInsights/workspaces/law-{n}"


def table(rows, columns=("Count",)):
    return json.dumps({"tables": [{"name": "PrimaryResult", "columns": [{"name": c, "type": "long"} for c in columns], "rows": rows}]})


def refused(code, message):
    return 400, {}, json.dumps({"error": {"message": "Bad", "code": "BadArgumentError",
                                         "innererror": {"code": code, "message": message}}})


class Session:
    """A signed-in managing-tenant session: Resource Graph rows and a token."""
    signed_in, cloud = True, "AzureCloud"
    account = {"user": {"name": "analyst@example.com"}}

    def __init__(self, folder, cloud="AzureCloud"):
        self.folder, self.name, self.calls, self.graph, self.tokens = Path(folder), cloud, [], [], 0

    def az(self, *args, timeout=None):
        self.calls.append(args)
        if args[:2] == ("cloud", "show"): return {"name": self.name}
        if args[:2] == ("account", "get-access-token"):
            self.tokens += 1; return {"accessToken": f"token-{self.tokens}"}
        sent = json.loads(Path(args[args.index("--body") + 1][1:]).read_text())
        self.graph.append(sent)
        if "solutions" in sent["query"]:
            return {"data": [{"id": "x", "workspace": workspace_path(1).upper()}]}
        if "$skipToken" not in sent["options"]:
            return {"data": [dict(id=workspace_path(n), name=f"law-{n}", subscriptionId=SUBS[n].upper(), resourceGroup="rg",
                                  customerId=IDS[n]) for n in (0, 1)], "$skipToken": "more"}
        return {"data": [dict(id=workspace_path(2), name="law-2", subscriptionId=SUBS[2], customerId=IDS[2]),
                         dict(id="broken", name="no-id", subscriptionId=SUBS[2], customerId=None)]}


class Service:
    """Log Analytics: answers counts from ``counts(workspace ID, run end)`` and keeps every request."""

    def __init__(self, counts=lambda workspace, end: 1, special=lambda workspace, payload: None):
        self.counts, self.special, self.sent, self.lock = counts, special, [], threading.Lock()

    def __call__(self, url, token, payload, timeout):
        workspace = re.search(r"/workspaces/([^/]+)/query$", url)[1]
        with self.lock: self.sent.append((workspace, token, payload))
        answer = self.special(workspace, payload)
        if answer: return answer
        if payload["timespan"] == "PT5M": return 200, {}, table([[0]])
        return 200, {}, table([[self.counts(workspace, payload["timespan"].split("/")[1])]])

    def runs(self, workspace=None):
        return [p for w, _, p in self.sent if p["timespan"] != "PT5M" and workspace in (None, w)]


class TuningCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.session = Session(self.temp.name)

    def logs(self, service, **options):
        return tuning.LogAnalytics(self.session, send=service, **options)


class ClientTests(TuningCase):
    def test_every_delegated_workspace_is_found_sentinel_first_and_named_by_the_library(self):
        rows = [dict(id=SUBS[n], name=f"Client {n}") for n in range(3)]
        snapshot = dict(clients=[dict(target="acme-primary", raw=dict(azure=dict(workspace_id=IDS[2].upper())))])
        found = tuning.find_clients(self.session, rows, snapshot)
        self.assertEqual([(c["name"], c["workspace"], c["sentinel"]) for c in found],
                         [("acme-primary", "law-2", True), ("Client 1", "law-1", True), ("Client 0", "law-0", False)])
        self.assertEqual(self.session.graph[0]["subscriptions"], SUBS[:3])
        self.assertEqual(self.session.graph[1]["options"]["$skipToken"], "more")  # Every page is read.
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])  # The request files are removed.

    def test_government_and_an_empty_sign_in_are_refused(self):
        with self.assertRaisesRegex(Stop, "public cloud"):
            tuning.find_clients(Session(self.temp.name, "AzureUSGovernment"), [dict(id=SUBS[0], name="A")])
        with self.assertRaisesRegex(Stop, "can't see any"): tuning.find_clients(self.session, [])


class ClockTests(unittest.TestCase):
    def test_ago_and_now_are_written_out_as_the_runs_time(self):
        clock = "datetime(2026-12-01T12:00:00Z)"
        for query, expected in (
                ("T | where t > ago(1h)", f"T | where t > ({clock} - (1h))"),
                ("let w = 2h; T | where t > ago(w)", f"let w = 2h; T | where t > ({clock} - (w))"),
                ("T | extend a = now(), b = now(-1d)", f"T | extend a = {clock}, b = ({clock} + (-1d))"),
                ("T | where t between (ago(2d) .. ago(1d))", f"T | where t between (({clock} - (2d)) .. ({clock} - (1d)))"),
                ("T | where t > ago(max_of(1h, totimespan(now() - x)))",
                 f"T | where t > ({clock} - (max_of(1h, totimespan({clock} - x))))")):
            with self.subTest(query=query): self.assertEqual(tuning.at_time(query, END), expected)

    def test_text_comments_and_other_names_are_left_alone(self):
        for query in ('T | where a == "ago(1h)" // now()', "T | extend ago = 1, b = d.now(1)", "T | where imago(1) > 0",
                      "T | where t > ago(1h", "T"):
            with self.subTest(query=query): self.assertEqual(tuning.at_time(query, END), query)

    def test_the_schedule_covers_the_period_with_one_look_back_per_run(self):
        windows = tuning.schedule(86400, HOUR, 4 * HOUR, END)
        self.assertEqual(len(windows), 24)
        self.assertEqual(windows[-1], (END - timedelta(hours=4), END))
        self.assertEqual(windows[0][1], END - timedelta(hours=23))
        for bad in ((86400, 60, HOUR), (86400, 2 * HOUR, HOUR), (86400, 2 * 86400, 2 * 86400), (86400, HOUR, 15 * 86400)):
            with self.subTest(bad=bad), self.assertRaises(Stop): tuning.schedule(*bad, END)


class AlertTests(unittest.TestCase):
    RUNS = [(END + timedelta(hours=n), count) for n, count in enumerate((0, 3, 200, None, 1, 0))]

    def count(self, **settings):
        found = tuning.alerts(self.RUNS, **settings); return found["alerts"], found["fired"], found["ran"]

    def test_threshold_grouping_and_pause(self):
        self.assertEqual(self.count(), (3, 3, 5))  # The run that couldn't be read is not counted.
        self.assertEqual(self.count(threshold=2), (2, 2, 5))
        self.assertEqual(self.count(operator="LessThan", threshold=1), (2, 2, 5))
        self.assertEqual(self.count(operator="Equal", threshold=1), (1, 1, 5))
        self.assertEqual(self.count(per_result=True), (3 + 150 + 1, 3, 5))  # Sentinel stops at 150 alerts a run.
        self.assertEqual(self.count(suppress=2 * HOUR), (2, 2, 3))  # The 200-result run falls in the first pause, the last in the second.
        self.assertEqual(tuning.alerts(self.RUNS)["peak"], 200)

    def test_every_operator_of_the_rule_builder_is_known(self):
        from sentinel_app.rule_builder_page import OPERATORS
        self.assertEqual({value for value, _ in OPERATORS}, set(tuning.OPERATORS))


class ReplayTests(TuningCase):
    WINDOWS = tuning.schedule(6 * HOUR, HOUR, HOUR, END)

    def test_each_client_is_asked_once_per_run_with_that_runs_window_and_clock(self):
        service = Service(lambda workspace, end: 5 if workspace == IDS[0] else 0)
        seen = []
        results = tuning.test_rule(self.logs(service), CLIENTS[:2], QUERY, self.WINDOWS, lambda *p: seen.append(p))
        self.assertEqual([r["client"]["name"] for r in results], ["acme", "bluesage"])
        self.assertEqual([count for _, count in results[0]["runs"]], [5] * 6)
        self.assertEqual({r["status"] for r in results}, {tuning.DONE})
        self.assertEqual(sorted(p["timespan"] for p in service.runs(IDS[0])),
                         [f"2026-12-01T{h:02d}:00:00Z/2026-12-01T{h + 1:02d}:00:00Z" for h in range(6, 12)])
        for payload in service.runs():
            end = payload["timespan"].split("/")[1]
            self.assertEqual(payload["query"], f"SigninLogs\n| where TimeGenerated > (datetime({end}) - (1h))\n| count")
        self.assertEqual(max(seen), (12, 12)); self.assertEqual(self.session.tokens, 1)

    def test_a_syntax_error_costs_one_query_and_keeps_the_analysts_own_columns(self):
        service = Service(special=lambda w, p: refused("SyntaxError", "Query could not be parsed at 'wher' on line [2,2]"))
        with self.assertRaises(QueryFailed) as caught:
            tuning.test_rule(self.logs(service), CLIENTS[:3], "SigninLogs\n| wher x > ago(1h)", self.WINDOWS)
        self.assertEqual(len(service.sent), 1)
        self.assertIn("ago(1h)", service.sent[0][2]["query"])  # Read as written, so [2,2] is a place in it.
        self.assertEqual(tuning.error_place(caught.exception.detail), (2, 2))

    def test_a_client_without_the_table_gets_the_reason_and_never_stops_the_others(self):
        service = Service(special=lambda w, p: refused("SemanticError", "Failed to resolve table 'SigninLogs'") if w == IDS[0] else None)
        first, second = tuning.test_rule(self.logs(service), CLIENTS[:2], QUERY, self.WINDOWS)
        self.assertEqual(first["status"], "Couldn't run: Failed to resolve table 'SigninLogs'")
        self.assertEqual({count for _, count in first["runs"]} | {len(first["runs"])}, {0} if not first["runs"] else {None, 6})
        self.assertEqual((second["status"], len(second["runs"])), (tuning.DONE, 6))
        self.assertEqual(service.runs(IDS[0]), [])

    def test_too_many_requests_waits_and_a_refused_token_is_renewed_once(self):
        answers = [(429, {"Retry-After": "7"}, ""), (401, {}, "expired"), None]
        service = Service(lambda w, e: 4, lambda w, p: answers.pop(0) if answers else None)
        pace = tuning.Pace(); waited = []
        with patch.object(pace, "pause", side_effect=waited.append):
            self.assertEqual(self.logs(service, pace=pace).count(IDS[0], QUERY, self.WINDOWS[0]), 4)
        self.assertEqual(waited, [7.0])
        self.assertEqual([token for _, token, _ in service.sent], ["token-1", "token-1", "token-2"])

    def test_the_pace_stays_under_the_limit(self):
        clock = [0.0]; pace = tuning.Pace(3, 30, lambda: clock[0])
        self.assertEqual([pace.delay() for _ in range(3)], [0, 0, 0])
        clock[0] = 10; self.assertEqual(pace.delay(), 20)
        clock[0] = 30; self.assertEqual(pace.delay(), 0)
        pace.pause(5); self.assertEqual(pace.delay(), 5)

    def test_runs_that_keep_failing_give_up_and_say_so(self):
        service = Service(special=lambda w, p: refused("SemanticError", "Too much data") if p["timespan"] != "PT5M" else None)
        with patch.object(tuning, "WORKERS", 1):
            result, = tuning.test_rule(self.logs(service), CLIENTS[:1], QUERY, tuning.schedule(86400, HOUR, HOUR, END))
        self.assertEqual(len(service.runs()), tuning.GIVE_UP)
        self.assertEqual(result["status"], "24 of 24 runs failed: Too much data")

    def test_stopping_keeps_what_finished(self):
        cancel = threading.Event()
        def counts(workspace, end):
            if len(service.runs()) >= 3: cancel.set()
            return 1
        service = Service(counts)
        with patch.object(tuning, "WORKERS", 1):
            result, = tuning.test_rule(self.logs(service, cancel=cancel), CLIENTS[:1], QUERY, self.WINDOWS)
        self.assertEqual((sum(count is not None for _, count in result["runs"]), result["status"]), (3, tuning.STOPPED))

    def test_a_workspace_with_no_data_counts_as_none_and_sizes_are_bounded(self):
        service = Service(special=lambda w, p: (204, {}, ""))
        result, = tuning.test_rule(self.logs(service), CLIENTS[:1], QUERY, self.WINDOWS)
        self.assertEqual({count for _, count in result["runs"]}, {0})
        with self.assertRaisesRegex(Stop, "at most 6,000"):
            tuning.test_rule(self.logs(service), CLIENTS[:1], QUERY, self.WINDOWS * 1001)

    def test_a_fresh_sign_in_is_asked_for_before_anything_is_sent(self):
        service = Service()
        with patch.object(self.session, "az", side_effect=AuthenticationRequired("sign in")), self.assertRaises(AuthenticationRequired):
            tuning.test_rule(self.logs(service), CLIENTS[:2], QUERY, self.WINDOWS)
        self.assertEqual(service.sent, [])


class PageTests(TuningCase):
    def setUp(self):
        super().setUp()
        p = patch.object(ui, "DATA", Path(self.temp.name)); p.start(); self.addCleanup(p.stop)
        roomy_screen(self)
        self.root = tk.Tk(); self.root.withdraw(); roomy_window(self.root)
        self.addCleanup(self.cleanup)
        self.app = ui.App(self.root)
        self.assertIsNone(self.app.tuning)  # Built when first needed, so it doesn't slow every start.
        self.page = self.app.tuning_page
        self.soon = []  # What the worker threads hand to the window, run on this thread as App.poll does.
        p = patch.object(self.app, "work", side_effect=self.work); p.start(); self.addCleanup(p.stop)
        p = patch.object(self.app, "call_soon", side_effect=self.soon.append); p.start(); self.addCleanup(p.stop)
        self.service = Service(lambda workspace, end: {IDS[0]: 3, IDS[1]: 0}.get(workspace, 1))
        p = patch.object(tuning.LogAnalytics.__init__, "__defaults__", (None, None, self.service)); p.start(); self.addCleanup(p.stop)

    def work(self, title, task, done=None, page="connect", failed=None):
        """App.work without the thread: the fake services answer at once."""
        result = task()
        while self.soon: self.soon.pop(0)()
        if done: done(result)

    def cleanup(self):
        for timer in self.root.tk.call("after", "info"): self.root.after_cancel(timer)
        self.root.destroy()

    def connect(self):
        self.app.session = self.session
        self.app.subscriptions = [dict(id=SUBS[n], name=f"Client {n}") for n in range(3)]
        with patch.object(tuning, "find_clients", return_value=[dict(client) for client in CLIENTS]):
            self.app.show_page("tuning"); self.root.update()

    def cells(self, key):
        return dict(zip(self.page.clients["columns"], self.page.clients.full_values(key)))

    def test_it_asks_for_the_managing_tenant_sign_in_then_lists_every_client(self):
        self.app.show_page("tuning"); self.root.update()
        self.assertIn("managing tenant", self.page.empty.text.get())
        self.app.show_page("connect"); self.root.update()  # Where the analyst signs in.
        self.connect()
        self.assertEqual(list(self.page.clients.get_children()), IDS)
        self.assertEqual(self.page.selected, set(IDS[:3]))  # The workspace without Sentinel is listed, not ticked.
        self.assertEqual(self.page.run_button.tooltip_text, "Type or paste the rule's query first.")

    def test_a_test_counts_alerts_and_the_threshold_applies_without_asking_again(self):
        self.connect(); page = self.page
        page.set_query(QUERY); page.vars["days"].set("1"); page.run(); self.root.update()
        asked = len(self.service.sent)
        self.assertEqual(asked, 3 + 3 * 24)
        self.assertEqual((self.cells(IDS[0])["alerts"], self.cells(IDS[0])["runs"], self.cells(IDS[0])["peak"]), ("24", "24 of 24", "3"))
        self.assertEqual(self.cells(IDS[1])["alerts"], "0"); self.assertEqual(self.cells(IDS[3])["status"], "Not run")
        self.assertEqual(page.summary.get(), "48 alerts across 3 clients in 24 hours")
        page.keep()
        page.vars["threshold"].set("2"); self.root.update()
        self.assertEqual(self.cells(IDS[2])["alerts"], "0")
        self.assertEqual((self.cells(IDS[2])["before"], self.cells(IDS[2])["change"]), ("24", "-24"))
        self.assertIn("before 48 (-24)", page.summary.get())
        self.assertEqual(len(self.service.sent), asked)
        page.vars["threshold"].set("x"); self.assertIn("whole number", page.summary.get())
        page.vars["threshold"].set("0"); page.vars["frequency"].set("PT30M")
        self.assertIn("Out of date", page.summary.get())
        self.assertEqual(str(page.keep_button.cget("state")), "disabled")

    def test_a_syntax_error_is_shown_on_the_page_and_marked_in_the_query(self):
        self.connect(); page = self.page
        self.service.special = lambda w, p: refused("SyntaxError", "Query could not be parsed at 'foo' on line [2,8]")
        page.set_query("SigninLogs\n| where foo bar"); page.run(); self.root.update()
        self.assertIn("could not be parsed", page.message.get()); self.assertTrue(page.banner.winfo_manager())
        self.assertEqual([str(i) for i in page.text.tag_ranges("kql-error")], ["2.8", "2.11"])
        self.assertFalse(page.running()); self.assertEqual(page.results, {})

    def test_a_clients_run_shows_its_results(self):
        self.connect(); page = self.page
        page.set_query(QUERY); page.vars["days"].set("1"); page.run()
        page.clients.selection_set(IDS[0]); self.root.update()
        self.assertEqual(page.detail.title_var.get(), "acme"); self.assertEqual(len(page.runs.cget("values")), 24)
        self.assertEqual(str(page.show_button.cget("state")), "normal")
        self.service.special = lambda w, p: (200, {}, table([["a@example.com", 3]], ("User", "Attempts")))
        page.show_button.invoke(); self.root.update()
        self.assertEqual(self.service.sent[-1][2]["query"].splitlines()[-1], "| take 51")
        self.assertEqual(page.rows_tree.full_values(page.rows_tree.get_children()[0]), ("a@example.com", "3"))
        page.clients.selection_set(IDS[1]); self.root.update()
        self.assertEqual(str(page.show_button.cget("state")), "disabled")
        self.assertIsNone(page.rows_tree); self.assertIn("No run", page.detail_text.get())

    def test_a_rule_goes_from_the_builder_and_back(self):
        builder, page = self.app.rule_builder, self.page
        form = valid_form(); form.update(query=QUERY, queryFrequency="PT15M", queryPeriod="PT1H", triggerThreshold="4",
                                         advanced="suppressionEnabled: true\nsuppressionDuration: PT5H\n"
                                                  "eventGroupingSettings:\n  aggregationKind: AlertPerResult\n")
        builder.load_form(form); builder.tune(); self.root.update()
        self.assertEqual(self.app.current_page(), "tuning"); self.assertEqual(page.query(), QUERY)
        self.assertEqual({key: page.vars[key].get() for key in ("frequency", "lookback", "threshold", "grouping", "pause")},
                         dict(frequency="PT15M", lookback="PT1H", threshold="4", grouping="AlertPerResult", pause="PT5H"))
        page.set_query(QUERY + "\n| where x"); page.vars["threshold"].set("9"); page.send_to_builder(); self.root.update()
        self.assertEqual(self.app.current_page(), "builder")
        self.assertEqual((builder.form()["query"], builder.form()["triggerThreshold"]), (QUERY + "\n| where x", "9"))
        self.assertEqual(builder.form()["id"], form["id"]); self.assertEqual(builder.form()["advanced"], form["advanced"])

    def test_signing_out_clears_the_clients_and_numbers(self):
        self.connect(); self.page.set_query(QUERY); self.page.vars["days"].set("1"); self.page.run()
        self.app.session = None; self.page.sync()
        self.assertEqual((self.page.found, self.page.results), ([], {}))
        self.assertIn("managing tenant", self.page.empty.text.get())

    def test_a_test_too_big_for_the_limit_cannot_start(self):
        self.connect(); page = self.page
        page.set_query(QUERY); page.vars["frequency"].set("PT5M"); page.vars["days"].set("30"); self.root.update()
        self.assertIn("at most 6,000", page.count.get()); self.assertEqual(str(page.run_button.cget("state")), "disabled")
        page.run(); self.assertEqual(self.service.sent, [])

    def test_a_stopped_test_says_so_and_is_not_compared(self):
        self.connect(); page = self.page
        page.set_query(QUERY); page.vars["days"].set("1"); page.before = {IDS[0]: 9}
        def counts(workspace, end):
            if len(self.service.runs()) >= 3: page.cancel.set()  # As Stop does.
            return 1
        self.service.counts = counts
        with patch.object(tuning, "WORKERS", 1): page.run()
        self.root.update()
        self.assertEqual(page.summary.get(), "3 alerts across 1 client in the runs that finished. The test was stopped before the end.")
        cells = self.cells(IDS[0])
        self.assertEqual((cells["alerts"], cells["per_day"], cells["change"], cells["status"]), ("3", "", "", tuning.STOPPED))
        self.assertEqual(str(page.keep_button.cget("state")), "disabled"); self.assertFalse(page.running())

    def test_the_csv_has_one_line_per_tested_client(self):
        self.connect(); page = self.page
        page.set_query(QUERY); page.vars["days"].set("1"); page.run()
        path = Path(self.temp.name) / "out.csv"
        with patch("sentinel_app.tuning_page.filedialog.asksaveasfilename", return_value=str(path)): page.save()
        with path.open(encoding="utf-8-sig") as stream: lines = list(csv.DictReader(stream))
        self.assertEqual([(line["Client"], line["Alerts"], line["Runs"]) for line in lines],
                         [("acme", "24", "24"), ("bluesage", "0", "24"), ("contoso", "24", "24")])


if __name__ == "__main__":
    unittest.main()
