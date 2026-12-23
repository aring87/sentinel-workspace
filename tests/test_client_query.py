"""Query clients: one query across several clients, offline. Azure CLI and Log Analytics are always a fake; nothing signs in."""
import csv
import json
import os
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from roomy_screen import roomy_screen, roomy_window
from sentinel_app import client_query as fleet
from sentinel_app import desktop_app as ui
from sentinel_app import desktop_backend as backend
from sentinel_app import log_analytics
from sentinel_app import query_page
from sentinel_app.auth_recovery import AuthenticationRequired
from sentinel_app.desktop_backend import Session, Stop
from sentinel_app.gov_onboarding import GOV_CLOUD
from sentinel_app.repository_catalog import catalog
from sentinel_app.signin_process import QueryCancelled, run_query
from test_query_runner import DENIED, MFA, SEMANTIC

SUBS = {name: f"{index}0000000-1111-4111-8111-111111111111" for index, name in enumerate("abcdefg", 1)}
IDS = {name: f"{index}0000000-2222-4222-8222-222222222222" for index, name in enumerate("abcdefg", 1)}


def client_file(name, enabled=True, **azure):
    azure = dict(dict(subscription_id=SUBS[name], workspace_id=IDS[name], workspace_name="law-" + name), **azure)
    return json.dumps(dict(version=1, target=name + "-primary", client=name, enabled=enabled, rules=[],
                           azure={key: value for key, value in azure.items() if value is not None})).encode()


def library(**extra):
    """a, b and c can be queried; d is GCC High, e has no workspace ID and f is switched off."""
    files = {f"clients/{name}/{name}.yml": raw for name, raw in dict(dict(
        a=client_file("a"), b=client_file("b"), c=client_file("c"), d=client_file("d", cloud=GOV_CLOUD),
        e=client_file("e", workspace_id=None), f=client_file("f", enabled=False)), **extra).items()}
    return catalog(files, "synthetic", "one")


def table(columns, rows, error=None):
    answer = {"tables": [{"name": "PrimaryResult", "columns": [{"name": name} for name in columns], "rows": rows}]}
    return dict(answer, error=error) if error else answer


class Azure:
    """Answers each workspace's query with what ``answers`` holds for its client, or raises it."""

    cloud, signed_in, account = "AzureCloud", True, {"user": {"name": "analyst@example.com"}}

    def __init__(self, folder, answers=None, cloud="AzureCloud"):
        self.folder, self.answers, self.name = Path(folder), answers or {}, cloud
        self.calls, self.sent, self.lock = [], {}, threading.Lock()
        self.active = self.most = 0
        self.urls, self.closing = [], threading.Event()

    def az(self, *args, timeout=None, cancel=None):
        with self.lock: self.calls.append(args)
        return {"name": self.name} if args[:2] == ("cloud", "show") else {"accessToken": "token"}

    def refresh_subscriptions(self): return [{"id": "sub", "tenantId": "tenant", "name": "Sub"}]

    def send(self, url, token, payload, timeout):
        """Log Analytics' side: what log_analytics.post returns. A Stop is Azure's own refusal, in its words."""
        name = next(name for name, workspace in IDS.items() if workspace in url)
        with self.lock:
            self.urls.append(url); self.sent[name] = payload
            self.active += 1; self.most = max(self.most, self.active)
        try:
            answer = self.answers.get(name, table(["User", "Count"], [[name + "@example.com", 1]]))
            if callable(answer): answer = answer(self)
            if isinstance(answer, Stop) and not isinstance(answer, AuthenticationRequired): return 400, {}, str(answer)
            if isinstance(answer, Exception): raise answer
            return 200, {}, json.dumps(answer)
        finally:
            with self.lock: self.active -= 1


def never(azure):
    """A query that hasn't answered when the test ends."""
    azure.closing.wait(20)
    raise OSError("closed")


class Offline(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.azure = Azure(self.temp.name)
        self.addCleanup(lambda: self.azure.closing.set())
        p = patch.object(log_analytics.LogAnalytics.__init__, "__defaults__", (None, None, lambda *args: self.azure.send(*args)))
        p.start(); self.addCleanup(p.stop)

    def run_on(self, names, answers=None, query="T", snapshot=None, limit=100, **options):
        self.azure = Azure(self.temp.name, answers)
        rows = {row["target"][0]: row for row in fleet.roster(snapshot or library())}
        return {result["client"]["target"][0]: result for result in
                fleet.run(self.azure, [rows[name] for name in names], query, 3600, limit, **options)}


class RosterTests(Offline):
    def test_every_client_is_listed_with_why_it_cannot_be_queried(self):
        rows = {row["target"][0]: row for row in fleet.roster(library())}
        self.assertEqual(list(rows), list("abcdef"))
        self.assertEqual([rows[name]["blocked"] for name in "abcdef"], ["", "", "", "GCC High", "No workspace ID", ""])
        self.assertIn("portal.azure.us", rows["d"]["why"]); self.assertIn("clients/e/e.yml", rows["e"]["why"])
        self.assertEqual([rows[name]["enabled"] for name in "af"], [True, False])

    def test_a_subscription_the_sign_in_does_not_list_is_a_warning_not_a_block(self):
        rows = {row["target"][0]: row for row in fleet.roster(library(), [SUBS["a"].upper()])}
        self.assertEqual((rows["a"]["note"], rows["b"]["blocked"]), ("", ""))
        self.assertEqual(rows["b"]["note"], "May lack access")
        self.assertEqual(rows["d"]["note"], "")  # Already blocked for a better reason.

    def test_client_files_the_library_could_not_read_are_reported(self):
        self.assertEqual(fleet.unread_files(library()), [])
        self.assertEqual(fleet.unread_files(library(g=b"version: 2")), ["clients/g/g.yml"])
        assigned = json.loads(client_file("g")); assigned["rules"] = [dict(path="rules/sentinel/gone.yml")]
        self.assertEqual(fleet.unread_files(library(g=json.dumps(assigned).encode())), [])  # Read; only a rule is missing.


class RunTests(Offline):
    def test_each_workspace_is_asked_once_read_only_with_the_range_and_the_cap(self):
        found = self.run_on("abc", query="T\n| where x == 1 // note", limit=500)
        self.assertEqual({result["status"] for result in found.values()}, {fleet.OK})
        self.assertEqual(self.azure.sent, {name: {"query": "T\n| where x == 1 // note\n| take 501", "timespan": "PT1H"}
                                           for name in "abc"})
        self.assertEqual([call[:2] for call in self.azure.calls],  # Once, however many clients; never switches account.
                         [("cloud", "show"), ("account", "get-access-token")])
        for url in self.azure.urls:
            self.assertRegex(url, r"^https://api\.loganalytics\.io/v1/workspaces/[0-9a-f-]{36}/query$")

    def test_one_failure_stops_nothing_and_says_what_to_do(self):
        cases = {"No access": (Stop(DENIED), "Lighthouse"), "Table or column missing": (Stop(SEMANTIC), "isfuzzy"),
                 "Timed out": (TimeoutError("timed out"), "shorter time range"),
                 "Sign in needed": (AuthenticationRequired(MFA), "Sign in again on Connect"),
                 "Too many queries": (Stop("ERROR: Too Many Requests({})"), "Wait a minute"),
                 "Didn't run": (RuntimeError("disk full"), "disk full")}
        for label, (error, words) in cases.items():
            with self.subTest(label=label):
                found = self.run_on("abc", {"b": error})
                self.assertEqual([found[name]["status"] for name in "abc"], [fleet.OK, fleet.FAILED, fleet.OK])
                self.assertEqual(found["b"]["label"], label); self.assertIn(words, found["b"]["message"])
                self.assertTrue(found["b"]["raw"]); self.assertEqual(found["b"]["rows"], [])
        self.assertEqual(self.run_on("a", {"a": Stop("ERROR: Please run 'az login' to setup account.")})["a"]["label"],
                         "Sign in needed")

    def test_blocked_clients_and_a_shared_workspace_are_reported_not_queried(self):
        shared = library(g=client_file("g", workspace_id=IDS["a"].upper()))
        found = self.run_on("adeg", snapshot=shared)
        self.assertEqual([found[name]["label"] for name in "adeg"],
                         ["1 row", "GCC High", "No workspace ID", "Same workspace as a-primary"])
        self.assertEqual(list(self.azure.sent), ["a"])

    def test_nothing_is_sent_from_an_azure_government_sign_in(self):
        rows = fleet.roster(library())[:1]
        azure = self.azure = Azure(self.temp.name, cloud=GOV_CLOUD)
        with self.assertRaisesRegex(Stop, "Azure Government"): fleet.run(azure, rows, "T", 3600, 100)
        self.assertEqual(azure.sent, {})

    def test_cut_off_and_incomplete_answers_say_so(self):
        many = table(["n"], [[index] for index in range(101)])
        part = table(["n"], [[1]], {"code": "PartialError", "message": "Query exceeded memory limits."})
        found = self.run_on("ab", {"a": many, "b": part})
        self.assertEqual((len(found["a"]["rows"]), found["a"]["label"]), (100, "100 rows, cut off"))
        self.assertEqual((found["b"]["label"], found["b"]["partial"]), ("1 row, incomplete", "Query exceeded memory limits."))

    def test_several_at_a_time_up_to_the_limit(self):
        gate = threading.Barrier(2, timeout=10)  # Passes only when two queries are under way together.
        def answer(azure): gate.wait(); return table(["n"], [])
        self.run_on("abcf", dict.fromkeys("abcf", answer), workers=2)
        self.assertEqual(self.azure.most, 2)

    def test_cancel_stops_those_running_and_waiting_and_keeps_the_answers(self):
        cancel, states = threading.Event(), []
        def progress(target, result):
            states.append((target[0], result and result["status"]))
            if ("a", fleet.OK) in states and ("b", None) in states: cancel.set()
        found = self.run_on("abc", {"b": never}, cancel=cancel, progress=progress, workers=1)
        self.assertEqual([found[name]["status"] for name in "abc"], [fleet.OK, fleet.CANCELLED, fleet.CANCELLED])
        self.assertEqual(len(found["a"]["rows"]), 1)
        self.assertNotIn("c", self.azure.sent)  # It never started.
        self.assertEqual(states, [("a", None), ("a", fleet.OK), ("b", None), ("b", fleet.CANCELLED), ("c", fleet.CANCELLED)])

    def test_a_final_render_step_is_left_out(self):
        for query, sent in (("T | summarize count() by x | render timechart", "T | summarize count() by x\n| take 101"),
                            ('T\n| render barchart with (title="A, b")\n// end', "T\n| take 101"),
                            ('T | where x has "| render pie"', 'T | where x has "| render pie"\n| take 101')):
            with self.subTest(query=query): self.assertEqual(fleet.prepared(query, 100), sent)
        with self.assertRaisesRegex(Stop, "empty"): fleet.prepared(" // nothing", 100)


class SessionCancelTests(Offline):
    URL = "https://api.loganalytics.io/v1/workspaces/" + IDS["a"] + "/query"

    def test_cancelling_ends_the_azure_cli_process_at_once(self):
        cancel, started = threading.Event(), time.monotonic()
        threading.Timer(0.3, cancel.set).start()
        with self.assertRaises(QueryCancelled):
            run_query([sys.executable, "-c", "import time; time.sleep(30)"], os.environ.copy(), cancel, 60)
        self.assertLess(time.monotonic() - started, 10)
        with self.assertRaisesRegex(Stop, "^The operation timed out"):  # query_runner knows this one.
            run_query([sys.executable, "-c", "import time; time.sleep(30)"], os.environ.copy(), threading.Event(), 0.1)

    def test_only_log_queries_can_be_cancelled(self):
        session = Session(self.temp.name); session.az_exe = "az.exe"
        with patch.object(backend, "run_query") as run:
            run.return_value.returncode, run.return_value.stdout, run.return_value.stderr = 0, "{}", ""
            session.az("rest", "--method", "post", "--url", self.URL, timeout=5, cancel=threading.Event())
            self.assertEqual(run.call_count, 1)
            for args in (("deployment", "sub", "create"), ("rest", "--method", "put", "--url", "https://management.azure.com/x"),
                         ("rest", "--url", self.URL + "/../other")):
                with self.subTest(args=args), self.assertRaisesRegex(Stop, "Only log queries"):
                    session.az(*args, cancel=threading.Event())
            self.assertEqual(run.call_count, 1)


class ResultTests(Offline):
    def test_columns_are_matched_by_name_across_clients(self):
        found = self.run_on("ab", {"a": table(["User", "Count"], [["u", 1]]), "b": table(["Count", "Client"], [[2, "x"]])})
        names, headings = fleet.combine(found.values())
        self.assertEqual((names, headings), (["User", "Count", "Client"], ["User", "Count", "Client (query)"]))
        self.assertEqual([fleet.aligned(found[name], names) for name in "ab"], [[["u", 1, None]], [[None, 2, "x"]]])

    def test_rows_shown_are_shared_between_clients(self):
        self.assertEqual(fleet.shares([5, 1000, 1000], 205), [5, 100, 100])
        self.assertEqual(fleet.shares([5, 0, 7], 100), [5, 0, 7]); self.assertEqual(fleet.shares([], 10), [])

    def test_csv_has_every_row_and_a_line_for_each_client_without_any(self):
        long = "x" * 5000
        found = self.run_on("abcd", {"a": table(["Text", "Number"], [["=cmd|' /C calc'!A0", -5], [long, None]]),
                                     "b": Stop(DENIED), "c": table(["Text"], [])})
        path = Path(self.temp.name) / "out.csv"
        fleet.write_csv(path, list(found.values()))
        with path.open(encoding="utf-8-sig", newline="") as stream: lines = list(csv.reader(stream))
        self.assertEqual(lines, [["Client target", "Client", "Workspace", "Status", "Text", "Number"],
                                 ["a-primary", "a", "law-a", "2 rows", "'=cmd|' /C calc'!A0", "-5"],  # No formula runs.
                                 ["a-primary", "a", "law-a", "2 rows", long, ""],  # Whole, unlike the list's cells.
                                 ["b-primary", "b", "law-b", "Failed: No access", "", ""],
                                 ["c-primary", "c", "law-c", "No rows", "", ""],
                                 ["d-primary", "d", "law-d", "Not queried: GCC High", "", ""]])


class PageTests(Offline):
    def setUp(self):
        super().setUp()
        data = Path(self.temp.name)
        for p in (patch.object(ui, "DATA", data), patch.object(backend, "DATA", data),
                  patch.object(ui, "create_handoff", return_value=None),
                  patch.object(query_page.rule_tuning, "find_clients", side_effect=lambda *args: self.reached)):
            p.start(); self.addCleanup(p.stop)
        self.reached = []  # What Lighthouse delegates, as find_clients says it.
        roomy_screen(self)
        self.root = tk.Tk(); self.root.withdraw(); self.app = ui.App(self.root); self.page = self.app.query_page
        self.addCleanup(self.close)

    def close(self):
        try:
            for timer in self.root.tk.call("after", "info"): self.root.after_cancel(timer)
            self.root.destroy()
        except tk.TclError: pass

    def open(self, answers=None, query="T | take 5", **extra):
        self.app.session = self.azure = Azure(self.temp.name, answers)
        self.app.catalog_page.snapshot = library(**extra); self.app.catalog_page.render()
        self.page.mode.set("query"); self.app.show_page("query"); self.root.update()
        self.until(lambda: self.page.looked is self.app.session and not self.app.busy)
        ui.kit.set_text(self.page.text, query)

    def until(self, condition):
        deadline = time.monotonic() + 15
        while not condition():
            self.assertLess(time.monotonic(), deadline, "timed out")
            self.root.update(); time.sleep(0.01)

    def run_query(self):
        self.page.run(); self.until(lambda: not self.app.busy)

    def statuses(self):
        return {self.page.visible[item][0]: self.page.clients.full_values(item)[1] for item in self.page.clients.get_children()}

    def rows(self):
        return [self.page.tree.full_values(item) for item in self.page.tree.get_children()]

    def test_is_the_sixth_page(self):
        self.assertEqual(ui.PAGES.index("query"), 5); self.assertTrue(self.root.bind("<Control-Key-6>"))
        self.app.show_page("query"); self.root.update()
        self.assertEqual(self.app.page_title.get(), "Query clients")

    def test_all_clients_start_ticked_except_those_switched_off_or_out_of_reach(self):
        self.open()
        self.assertEqual(self.page.selected, {"a-primary", "b-primary", "c-primary"})
        self.assertEqual(self.statuses(), dict(a="", b="", c="", d="GCC High", e="No workspace ID", f="Switched off"))
        self.assertEqual(self.page.count.get(), "3 of 6 ticked · 2 can't be queried")
        self.assertEqual(self.page.run_button.cget("text"), "Run on 3 clients")
        self.page.toggle("3"); self.assertNotIn("d-primary", self.page.selected)  # GCC High can't be ticked.
        self.page.toggle("0"); self.page.toggle("5")
        self.assertEqual(self.page.selected, {"b-primary", "c-primary", "f-primary"})
        self.app.catalog_page.render(); self.page.update()  # Another read of the library keeps the choice.
        self.assertEqual(self.page.selected, {"b-primary", "c-primary", "f-primary"})
        self.page.toggle_shown(); self.page.toggle_shown(); self.assertEqual(self.page.selected, set())
        self.assertEqual(str(self.page.run_button.cget("state")), "disabled")

    def test_clients_lighthouse_reaches_that_the_library_lacks_are_listed_and_queried(self):
        client = dict(name="Gamma Ltd", workspace="law-g", workspace_id=IDS["g"], subscription="Gamma Ltd", sentinel=True)
        self.reached = [client, dict(client, name="a-primary", workspace_id=IDS["a"]), dict(client, workspace_id="x", sentinel=False)]
        self.open(); self.assertEqual(self.page.count.get(), "4 of 7 ticked · 2 can't be queried")
        self.assertEqual(self.page.status(self.page.targets["Gamma Ltd"])[0], "Not in library")
        self.run_query(); self.assertEqual(sorted(self.azure.sent), list("abcg"))
        self.assertIn(("Gamma Ltd", "g@example.com", "1"), self.rows())
        place = dict(subscription_id="s", resource_group="rg", tenant_id="t")  # A client file may leave out where its workspace is.
        self.assertEqual(fleet.placed(dict(azure=dict(workspace_id=IDS["g"].upper(), subscription_id="own")), [dict(client, **place)])["azure"],
                         dict(workspace_id=IDS["g"].upper(), subscription_id="own", resource_group="rg", tenant_id="t", workspace_name="law-g"))
        self.assertEqual([row["target"] for row in fleet.delegated([client, dict(client, workspace="two", workspace_id="y")], [])],
                         ["law-g / Gamma Ltd", "two / Gamma Ltd"])

    def test_workspaces_that_share_a_name_each_get_their_own_row_tick_and_answer(self):
        same = dict(name="Azure subscription 1", subscription="Azure subscription 1", workspace="law-sentinel", sentinel=True)
        self.reached = [dict(same, workspace_id=IDS["a"]), dict(same, workspace_id=IDS["b"]), dict(same, workspace="other", workspace_id=IDS["g"])]
        with patch.object(sys.modules[__name__], "library", lambda: catalog({"clients/c/c.yml": client_file("c")}, "synthetic", "one")): self.open()
        self.assertEqual(self.page.count.get(), "4 of 4 ticked"); self.assertEqual(self.page.run_button.cget("text"), "Run on 4 clients")
        self.run_query(); self.assertEqual(sorted(self.azure.sent), list("abcg"))
        self.assertEqual(sorted(row[1] for row in self.rows()), [name + "@example.com" for name in "abcg"])
        self.assertEqual(len({row[0] for row in self.rows()}), 4)
        name = next(target for target, row in self.page.targets.items() if row["workspace_id"] == IDS["b"])
        self.assertTrue(name.startswith("law-sentinel " + IDS["b"][:8]), name); self.assertIn(IDS["b"], self.page.targets[name]["why"])

    def test_no_two_clients_ever_share_a_name(self):
        found = [dict(name=("Azure subscription 1", "azure Subscription 1", "Pay-As-You-Go")[number % 3], subscription="s", sentinel=True,
                      workspace=("law-sentinel", "LAW-Sentinel", "b-primary", f"law-{number}")[number % 4],
                      workspace_id=f"{number // 2:08x}-0000-0000-0000-{number:012x}") for number in range(131)]
        rows = fleet.roster(library()); extra = fleet.delegated(found + [dict(found[0], name="B-primary", workspace_id="z" * 36)], rows)
        names = [row["target"].casefold() for row in rows + extra]
        self.assertEqual((len(extra), len(set(names))), (132, len(names)))
        with self.assertRaisesRegex(Stop, "same name"): fleet.split([rows[0], dict(rows[1], target=rows[0]["target"])])

    def test_not_being_able_to_ask_lighthouse_is_said_and_stops_nothing(self):
        with patch.object(query_page.rule_tuning, "find_clients", side_effect=Stop("no")): self.open()
        self.assertIn("couldn't check Lighthouse", self.page.count.get()); self.assertEqual(len(self.page.selected), 3)

    def test_the_choice_outlives_a_reload_and_a_client_that_returns_is_ticked(self):
        self.open(); self.page.toggle("0"); library_page = self.app.catalog_page
        library_page.snapshot = None; self.page.update()  # Between two reads of the library.
        library_page.snapshot = library(); self.page.update()
        self.assertEqual(self.page.selected, {"b-primary", "c-primary"})
        library_page.snapshot = library(b=client_file("b", enabled=False), c=client_file("c", workspace_id=None))
        self.page.update()
        self.assertEqual(self.page.selected, {"b-primary"})  # Ticked already, so it stays; c can't be queried now.
        library_page.snapshot = catalog({}, "synthetic", "two"); self.page.update()
        self.assertEqual(self.page.selected, set())
        library_page.snapshot = library(); self.page.update()
        self.assertEqual(self.page.selected, {"a-primary", "b-primary", "c-primary"})

    def test_a_run_on_all_clients_shows_rows_together_and_names_the_rest(self):
        self.open({"b": Stop(DENIED), "c": table(["User"], [["one"], ["two"]])}); self.run_query()
        self.assertEqual(self.rows(), [("a-primary", "a@example.com", "1"), ("c-primary", "one", ""), ("c-primary", "two", "")])
        self.assertEqual(self.statuses(), dict(a="1 row", b="No access", c="2 rows", d="GCC High", e="No workspace ID",
                                               f="Switched off"))
        self.assertEqual(self.page.notice.get(), "No results: b-primary (no access).\nNot queried: d-primary (GCC High), "
                                                 "e-primary (no workspace ID), f-primary (switched off).")
        self.assertTrue(self.page.summary.get().startswith("3 rows from 2 of 6 clients  ·  the last day"))
        self.assertEqual({sent["timespan"] for sent in self.azure.sent.values()}, {"P1D"})
        self.page.clients.focus("1")
        with patch.object(query_page.kit, "alert") as alert: self.page.show_details()
        self.assertEqual(alert.call_args.args[1], "b-primary: no access"); self.assertIn("InsufficientAccess", alert.call_args.kwargs["details"])

    def test_a_run_on_certain_clients_asks_only_those(self):
        self.open(); self.page.only("b-primary")
        self.page.range.set("Last 7 days"); self.page.limit.set("1,000"); self.run_query()
        self.assertEqual(self.azure.sent, {"b": {"query": "T | take 5\n| take 1001", "timespan": "P7D"}})
        self.assertEqual(self.page.notice.get(), "")  # The others were left out on purpose.
        self.assertFalse(self.page.banner.winfo_manager())

    def test_cancel_keeps_the_answers_already_in(self):
        self.open({"b": never, "c": never}); self.page.run()
        self.until(lambda: self.statuses()["a"] == "1 row" and self.statuses()["b"] == "Running…")
        self.assertTrue(self.page.cancel_button.winfo_manager())
        self.page.cancel_button.invoke(); self.until(lambda: not self.app.busy)
        self.assertEqual(self.rows(), [("a-primary", "a@example.com", "1")])
        self.assertIn("Cancelled before answering: b-primary, c-primary.", self.page.notice.get())
        self.assertFalse(self.page.cancel_button.winfo_manager())
        self.assertEqual(str(self.page.run_button.cget("state")), "normal")

    def test_closing_the_window_cancels(self):
        self.open({"b": never}); self.page.run(); cancel = self.page.cancel
        self.until(lambda: self.statuses()["b"] == "Running…")
        self.root.destroy(); self.assertTrue(cancel.is_set())

    def test_a_query_that_cannot_run_is_explained_without_asking_azure(self):
        self.open()
        for query, words in (("", "The query is empty"), ("T |", "ends with |"), ('T | where a == "x', "Fix the query first")):
            with self.subTest(query=query):
                ui.kit.set_text(self.page.text, query); self.page.run()
                self.assertIn(words, self.page.notice.get()); self.assertFalse(self.app.busy)
        self.assertEqual(self.azure.calls, [])

    def test_says_what_is_missing_first(self):
        self.app.show_page("query"); self.root.update()
        self.assertIn("rule library", self.page.results_empty.text.get())
        self.open(); self.app.session = None; self.page.update()
        self.assertIn("Sign in on Connect", self.page.results_empty.text.get())
        self.azure.cloud = GOV_CLOUD; self.app.session = self.azure; self.page.update()
        self.assertIn("Azure Government", self.page.results_empty.text.get())
        self.assertEqual(str(self.page.run_button.cget("state")), "disabled")

    def test_cut_off_rows_and_a_needed_sign_in_are_stated(self):
        self.open({"a": table(["n"], [[index] for index in range(101)]), "b": AuthenticationRequired(MFA)}); self.run_query()
        self.assertIn("Cut off at 100 rows, with more to read: a-primary.", self.page.notice.get())
        self.assertEqual(self.page.banner.action_button.cget("text"), "Go to Connect")
        self.assertEqual(self.statuses()["a"], "100 rows, cut off")

    def test_a_big_answer_is_shown_in_part_and_saved_whole(self):
        self.open({"a": table(["n"], [[index] for index in range(90)])}, b=client_file("b", enabled=False))
        with patch.multiple(query_page, MAX_CELLS=40, MIN_ROWS=5): self.run_query()  # Four columns, so ten rows.
        self.assertEqual([row[0] for row in self.rows()].count("c-primary"), 1)  # A small client isn't crowded out.
        self.assertIn("showing 10, shared between the clients; Save CSV has them all", self.page.summary.get())
        path = Path(self.temp.name) / "out.csv"
        with patch.object(query_page.filedialog, "asksaveasfilename", return_value=str(path)): self.page.save()
        with path.open(encoding="utf-8-sig") as stream: self.assertEqual(len(list(csv.reader(stream))), 1 + 91 + 4)

    def test_signing_out_clears_the_results(self):
        self.open(); self.run_query(); self.assertTrue(self.rows())
        self.app.session = None; self.app.sync_busy()
        self.assertEqual(self.rows(), []); self.assertIsNone(self.page.outcomes)

    def test_fits_the_smallest_window(self):
        self.open(); self.root.deiconify(); roomy_window(self.root)
        self.root.geometry("%dx%d" % (ui.px(1120), ui.px(740))); self.root.update(); self.run_query(); self.root.update()
        bottom = self.root.winfo_rooty() + self.root.winfo_height()
        for widget in (self.page.run_button, self.page.boxes[1], self.page.tree, self.page.save_button):
            self.assertTrue(widget.winfo_ismapped()); self.assertLess(widget.winfo_rooty() + widget.winfo_height(), bottom)
        self.assertGreater(self.page.clients.winfo_height(), ui.px(300))
        self.assertGreater(self.page.text.winfo_height(), ui.px(70)); self.assertGreater(self.page.tree.winfo_height(), ui.px(60))


if __name__ == "__main__":
    unittest.main()
