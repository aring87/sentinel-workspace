"""Hunts: a saved set of queries on every client, offline. Azure CLI and Log Analytics are always a fake."""
import csv
import json
import re
import tempfile
import threading
import time
import tkinter as tk
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from roomy_screen import roomy_screen, roomy_window
from sentinel_app import client_query as fleet
from sentinel_app import desktop_app as ui
from sentinel_app import desktop_backend as backend
from sentinel_app import hunts, kql_parser, log_analytics, query_page
from sentinel_app.auth_recovery import AuthenticationRequired
from sentinel_app.desktop_backend import Stop
from sentinel_app.paths import DOCS, HUNTS
from test_client_query import IDS, Azure, Offline, library, never, table
from test_kql_parser import quiet
from test_query_runner import DENIED, MFA

HUNT = b"""name: Two tables
lookback: 7d
inputs:
  who: {label: Account, type: user, required: true}
  ips: {label: Addresses, type: ip_list}
queries:
  - name: Alerts
    tables: [SecurityAlert]
    techniques: [T1078]
    query: |
      SecurityAlert
      | where Entities has who
  - name: Sign-ins
    tables: [SigninLogs, AuditLogs]
    query: SigninLogs | where IPAddress in (ips)
"""
SECRET = 'x" | take 1 //\\'


def no_table(name):
    return Stop('ERROR: Bad Request({"error":{"message":"The request had some invalid properties","code":"BadArgumentError",'
                '"innererror":{"code":"SemanticError","message":"A semantic error occurred.","innererror":{"code":"SEM0100",'
                '"message":"\'where\' operator: Failed to resolve table or column expression named \'' + name + '\'"}}}})')


SYNTAX = Stop('ERROR: Bad Request({"error":{"code":"BadArgumentError","message":"x","innererror":{"code":"SyntaxError",'
              '"message":"A recognition error occurred."}}})')


def setUpModule():
    unittest.addModuleCleanup(quiet)  # Hunts are read with the shared KQL parser.


class Estate(Azure):
    """Clients that answer by table: ``finds`` holds {(client, first table): answer} and ``sends`` {client: tables with
    data}. Everything else is empty, and every client sends both tables unless told otherwise."""

    def __init__(self, folder, finds=None, sends=None, ids=IDS, **options):
        super().__init__(folder, **options)
        self.finds, self.sends, self.ids, self.queries = finds or {}, sends or {}, {v: k for k, v in ids.items()}, []

    def send(self, url, token, payload, timeout):
        name, text = self.ids[re.search(r"workspaces/([^/]+)/", url)[1]], payload["query"]
        read = re.sub(r"^(let [^;]*; )+", "", text).split()[0]
        with self.lock: self.queries.append((name, read, payload))
        if read == "Usage":
            answer = self.sends.get(name, ["SecurityAlert", "SigninLogs", "AuditLogs"])
            if not isinstance(answer, Exception): answer = table(["DataType", "MB"], [[item, 1] for item in answer])
        else: answer = self.finds.get((name, read), table(["n"], []))
        self.answers = {name: answer}
        if callable(answer): answer = answer(self)
        if isinstance(answer, Exception) and isinstance(answer, Stop) and not isinstance(answer, AuthenticationRequired):
            return 400, {}, str(answer)
        if isinstance(answer, Exception): raise answer
        return 200, {}, json.dumps(answer)

    def asked(self, read):
        return sorted(name for name, table_read, _ in self.queries if table_read == read)


class FileTests(unittest.TestCase):
    def broken(self, old, new):
        with self.assertRaises(hunts.HuntError) as caught: hunts.parse(HUNT.replace(old, new, 1))
        return str(caught.exception)

    def test_every_hunt_that_comes_with_the_app_can_be_read_and_its_kql_is_sound(self):
        found, problems = hunts.load(HUNTS, HUNTS / "none")
        self.assertEqual(problems, []); self.assertEqual(len(found), 10)
        samples = dict(text="Impossible travel", user="a@example.com", ip="192.0.2.1", domain="example.com", hash="a" * 64)
        for hunt in found:
            typed = {key: samples[spec["type"].removesuffix("_list")] for key, spec in hunt["inputs"].items()}
            jobs, left_out, _ = hunts.fill(hunt, typed)
            self.assertEqual(left_out, [])
            for job in jobs:
                with self.subTest(hunt=hunt["name"], query=job["name"]):
                    self.assertEqual([str(issue) for issue in kql_parser.check(job["text"]).issues], [])
                    self.assertLessEqual(set(job["tables"]), hunts.words(job["query"]))  # It reads the tables it names.

    def test_a_file_that_cannot_be_used_says_why(self):
        for old, new, words in ((b"lookback: 7d", b"lookback: 8d", "lookback must be one of"),
                                (b"    tables: [SecurityAlert]\n", b"", "Query 1 needs tables"),
                                (b"    techniques", b"    technique", "doesn't know: technique"),
                                (b"type: user", b"type: person", "type must be one of"),
                                (b"  who:", b"  where:", "KQL doesn't use"), (b"  who:", b"  Who:", "small letters"),
                                (b"name: Sign-ins", b"name: alerts", "Two queries are named"),
                                (b"in (ips)", b"in (x)", "No query uses the input ips"),
                                (b"has who", b"has who |", "ends with |"), (b"name: Two tables", b"name: [", "YAML")):
            with self.subTest(words=words): self.assertIn(words, self.broken(old, new))

    def test_own_hunts_are_listed_with_the_apps_and_one_bad_file_hides_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            app, own = Path(folder) / "app", Path(folder) / "own"; app.mkdir(); own.mkdir()
            (app / "a.yml").write_bytes(HUNT); (own / "a.yaml").write_bytes(HUNT); (own / "bad.yml").write_bytes(b"name: x")
            found, problems = hunts.load(app, own)
        self.assertEqual([hunt["title"] for hunt in found], ["Two tables", "Two tables (mine)"])
        self.assertEqual([name for name, _ in problems], ["bad.yml"])


    def test_the_example_in_the_guide_works(self):
        example = re.search(r"```yaml\n(.*?)```", (DOCS / "HUNTS.md").read_text(encoding="utf-8"), re.S)[1]
        self.assertEqual(len(hunts.parse(example.encode())["queries"]), 2)


class InputTests(unittest.TestCase):
    def fill(self, **typed): return hunts.fill(hunts.parse(HUNT), typed)

    def test_values_reach_the_query_only_as_quoted_text(self):
        hunt = hunts.parse(HUNT.replace(b"type: user", b"type: text"))
        text = hunts.fill(hunt, dict(who=SECRET))[0][0]["text"]
        self.assertEqual(text.splitlines()[0], 'let who = "x\\" | take 1 //\\\\"; SecurityAlert')
        self.assertEqual(kql_parser.check(text).errors, [])  # Line 2 of the file is still line 2.
        self.assertEqual(text.splitlines()[1], "| where Entities has who")

    def test_addresses_are_read_as_reports_write_them(self):
        for kind, text, expected in (("ip", "1.2.3[.]4", "1.2.3.4"), ("ip", "2001:DB8::1", "2001:db8::1"), ("ip", "1.2.3.0/24", None),
                                     ("domain", "hxxps://Evil[.]example[.]com/a?b", "evil.example.com"), ("domain", "nodots", None),
                                     ("hash", "A" * 40, "a" * 40), ("hash", "a" * 41, None), ("user", "a@b.com", "a@b.com"),
                                     ("user", "jo smith", None), ("text", "a\nb", None)):
            with self.subTest(text=text): self.assertEqual(hunts.clean(kind, text), expected)
        self.assertEqual(self.fill(who="a@b.com", ips="1.1.1.1, 2.2.2.2\n1.1.1.1")[2]["ips"], ["1.1.1.1", "2.2.2.2"])

    def test_queries_without_their_input_are_left_out_and_wrong_ones_named(self):
        jobs, left_out, _ = self.fill(who="a@b.com")
        self.assertEqual(([job["name"] for job in jobs], [query["name"] for query in left_out]), (["Alerts"], ["Sign-ins"]))
        for typed, key, words in ((dict(), "who", "Fill in Account"), (dict(who="a@b.com", ips="1.1.1.1 10.0.0.0/8"), "ips", "Ranges")):
            with self.subTest(key=key), self.assertRaisesRegex(hunts.InputError, words) as caught: self.fill(**typed)
            self.assertEqual(caught.exception.key, key)


class RunTests(Offline):
    def hunt(self, names="abc", finds=None, sends=None, snapshot=None, clients=None, **options):
        self.azure = Estate(self.temp.name, finds, sends)
        self.jobs = hunts.fill(hunts.parse(HUNT), dict(who="a@b.com", ips="1.1.1.1"))[0]
        rows = {row["target"][0]: row for row in fleet.roster(snapshot or library())}
        self.clients = [rows[name] for name in names]
        return {(number, target[0]): result for (number, target), result in
                hunts.run(self.azure, self.clients, self.jobs, 7 * 86400, 100, **options).items()}

    def kinds(self, found, number): return {name: result["kind"] for (job, name), result in found.items() if job == number}

    def test_every_query_goes_to_every_client_with_one_sign_in(self):
        found = self.hunt(finds={("b", "SecurityAlert"): table(["n"], [[1], [2]])})
        self.assertEqual(self.kinds(found, 0), dict(a="clean", b="hits", c="clean"))
        self.assertEqual((self.azure.asked("SecurityAlert"), self.azure.asked("SigninLogs")), (list("abc"), list("abc")))
        self.assertEqual([call[0] for call in self.azure.calls], ["cloud", "account"])
        self.assertEqual({(read == "Usage", payload["timespan"]) for _, read, payload in self.azure.queries}, {(False, "P7D"), (True, "P30D")})

    def test_finding_nothing_is_clean_only_where_the_data_is_sent(self):
        found = self.hunt(sends=dict(a=["SigninLogs"], b=[], c=Stop(DENIED)))
        self.assertEqual(self.kinds(found, 0), dict(a="no data", b="no data", c="unsure"))
        self.assertEqual(self.kinds(found, 1), dict(a="unsure", b="no data", c="unsure"))
        self.assertIn("no data in AuditLogs", found[1, "a"]["label"]); self.assertIn("not checked", found[1, "c"]["label"])
        self.assertEqual(self.azure.asked("Usage"), list("abc"))  # Once for each, whatever the number of queries.

    def test_alerts_are_looked_for_over_a_month_before_a_client_is_said_to_send_none(self):
        found = self.hunt(sends=dict(a=[]))
        self.assertIn("in the last 30 days", found[0, "a"]["message"]); self.assertIn("in the time range", found[1, "a"]["message"])
        text = next(payload["query"] for _, read, payload in self.azure.queries if read == "Usage")
        self.assertIn('TimeGenerated >= ago(604800s) or DataType in ("SecurityAlert", "SecurityIncident")', text)
        self.assertEqual([str(issue) for issue in kql_parser.check(text).issues], [])

    def test_a_table_the_workspace_lacks_is_missing_data_but_a_misspelt_column_is_a_failure(self):
        found = self.hunt("ab", {("a", "SecurityAlert"): no_table("SecurityAlert"), ("b", "SecurityAlert"): no_table("Entitees")},
                          dict(a=["SigninLogs", "AuditLogs"]))
        self.assertEqual(self.kinds(found, 0), dict(a="no data", b="failed"))
        found = self.hunt("a", {("a", "SigninLogs"): no_table("SigninLogs")}, dict(a=["AuditLogs"]))
        self.assertEqual(found[1, "a"]["kind"], "failed")  # AuditLogs has data that was never read.

    def test_a_client_that_refuses_is_asked_once_and_stops_no_other(self):
        found = self.hunt(finds={("b", "SecurityAlert"): Stop(DENIED)}, workers=1)
        self.assertEqual([found[number, "b"]["label"] for number in (0, 1)], ["No access", "No access"])
        self.assertEqual(self.azure.asked("SigninLogs"), ["a", "c"]); self.assertEqual(self.kinds(found, 1)["c"], "clean")

    def test_a_query_no_client_can_read_is_not_sent_to_all(self):
        found = self.hunt(finds={(name, "SecurityAlert"): SYNTAX for name in "abc"}, workers=1)
        self.assertEqual(self.azure.asked("SecurityAlert"), ["a"])
        self.assertEqual([found[0, name]["client"]["target"][0] for name in "abc"], list("abc"))

    def test_cancel_keeps_the_answers_and_ends_at_once(self):
        cancel, started = threading.Event(), time.monotonic()
        threading.Timer(0.5, cancel.set).start()
        found = self.hunt(finds={("a", "SecurityAlert"): table(["n"], [[1]]), ("b", "SecurityAlert"): never}, cancel=cancel, workers=1)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.kinds(found, 0), dict(a="hits", b="cancelled", c="cancelled"))

    def test_an_expired_sign_in_is_said_before_any_query(self):
        with patch.object(Estate, "az", side_effect=AuthenticationRequired(MFA)), self.assertRaises(AuthenticationRequired): self.hunt()
        self.assertEqual(self.azure.queries, [])

    def test_a_hundred_and_seventeen_clients(self):
        names = [f"client-{number:03d}" for number in range(117)]
        ids = {name: f"{number:08d}-2222-4222-8222-222222222222" for number, name in enumerate(names)}
        clients = [dict(target=name, client=name, workspace="law", workspace_id=ids[name], enabled=True, blocked="", why="", note="")
                   for name in names]
        hit = {names[number] for number in range(0, 117, 13)}
        self.azure = Estate(self.temp.name, {(name, "SecurityAlert"): table(["n"], [[1]]) for name in hit}, ids=ids)
        jobs = hunts.fill(hunts.parse(HUNT), dict(who="a@b.com"))[0]; seen = []
        with patch.object(log_analytics.Pace, "delay", return_value=0):  # Not held to Microsoft's rate: nothing is sent.
            found = hunts.run(self.azure, clients, jobs, 86400, 100, progress=lambda *args: seen.append(args))
        self.assertEqual({target for (_, target), result in found.items() if result["kind"] == "hits"}, hit)
        self.assertEqual((len(found), len(self.azure.asked("SecurityAlert")), len(self.azure.calls)), (117, 117, 2))
        self.assertEqual(sum(result is not None for *_, result in seen), 117)

    def test_saved_results_say_what_was_run_and_what_came_of_every_client(self):
        found = self.hunt("abd", {("a", "SecurityAlert"): table(["Name"], [["=cmd()"]]),
                                  ("b", "SecurityAlert"): Stop(DENIED), ("b", "SigninLogs"): Stop(DENIED)})
        results = {(number, client["target"]): found[number, client["target"][0]] for number in (0, 1) for client in self.clients}
        hunt = hunts.parse(HUNT); ran = dict(stamp=datetime(2026, 12, 23, 9, 30), seconds=604800, limit=100)
        base = hunts.export(self.temp.name, hunt, self.jobs, [], dict(who="a@b.com", ips=["1.1.1.1"]), self.clients, results, ran)
        self.assertEqual(sorted(path.name for path in base.iterdir()), ["01-alerts.csv", "02-sign-ins.csv", "hunt.txt", "summary.csv"])
        with (base / "summary.csv").open(encoding="utf-8-sig", newline="") as stream: rows = list(csv.reader(stream))
        self.assertEqual([row[0:1] + row[3:] for row in rows[1:]], [["a-primary", "1", "1 row", "No rows"],
                         ["b-primary", "0", "Failed: No access", "Failed: No access"], ["d-primary", "0", "GCC High", "GCC High"]])
        self.assertIn("'=cmd()", (base / "01-alerts.csv").read_text(encoding="utf-8-sig"))  # No formula runs.
        text = (base / "hunt.txt").read_text(encoding="utf-8")
        for words in ("Account: a@b.com", 'let who = "a@b.com"; SecurityAlert', "T1078"): self.assertIn(words, text)


class PageTests(Offline):
    def setUp(self):
        super().setUp()
        data = Path(self.temp.name)
        (data / "hunts").mkdir(); (data / "hunts" / "two.yml").write_bytes(HUNT)
        for p in (patch.object(ui, "DATA", data), patch.object(backend, "DATA", data), patch.object(ui, "create_handoff", return_value=None),
                  patch.object(query_page.rule_tuning, "find_clients", return_value=[])):
            p.start(); self.addCleanup(p.stop)
        roomy_screen(self)
        self.root = tk.Tk(); self.root.withdraw(); self.app = ui.App(self.root); self.page = self.app.query_page; self.view = self.page.hunt
        self.addCleanup(self.close)

    def close(self):
        try:
            for timer in self.root.tk.call("after", "info"): self.root.after_cancel(timer)
            self.root.destroy()
        except tk.TclError: pass

    def open(self, finds=None, sends=None):
        self.app.session = self.azure = Estate(self.temp.name, finds, sends)
        self.app.catalog_page.snapshot = library(); self.app.catalog_page.render()
        self.app.show_page("query"); self.page.mode.set("hunt"); self.settle()
        self.view.box.current([hunt["title"] for hunt in self.view.hunts].index("Two tables")); self.view.pick()
        self.view.fields["who"][0].set("a@b.com"); self.view.fields["ips"][0].set("1.1.1.1")

    def run_hunt(self):
        self.page.run(); self.settle()

    def settle(self):
        deadline = time.monotonic() + 15; self.root.update()
        while self.app.busy or self.page.looked is not self.app.session:
            self.assertLess(time.monotonic(), deadline, "timed out"); self.root.update(); time.sleep(0.01)
        self.root.update()

    def test_starts_on_the_hunt_for_one_alert_at_many_clients(self):
        self.app.show_page("query"); self.page.mode.set("hunt"); self.root.update()
        self.assertEqual(self.view.hunt["name"], "Same alert across clients")

    def test_clients_with_hits_come_first_and_can_be_queried_together_next(self):
        self.open({("b", "SecurityAlert"): table(["Name"], [["one"], ["two"]])}, dict(c=["SigninLogs"])); self.run_hunt()
        self.assertEqual([key for key, _ in self.view.grid.rows], ["b-primary", "c-primary", "a-primary", "d-primary", "e-primary", "f-primary"])
        self.assertEqual([self.view.square(name + "-primary", 0)[0] for name in "abcd"], ["0", "2", "No data", "GCC High"])
        self.assertTrue(self.view.summary.whole.startswith("Hits at 1 of 6 clients  ·  1 clear  ·  4 not sure"))
        self.assertEqual([self.page.status(self.page.targets[name + "-primary"])[0] for name in "abc"], ["Nothing found", "Hits in 1 of 2", "Not sure"])
        self.view.filter.set("hits"); self.assertEqual(len(self.view.grid.rows), 1)
        self.view.tick_button.invoke()
        self.assertEqual(self.page.selected, {"b-primary"}); self.assertEqual(self.page.run_button.cget("text"), "Run hunt on 1 client")
        self.page.mode.set("query"); self.assertEqual(self.page.selected, {"b-primary"})

    def test_a_square_opens_its_rows_and_the_query_can_be_changed_and_run_again(self):
        self.open({(name, "SecurityAlert"): table(["Name"], [[name]]) for name in "ab"}); self.run_hunt()
        self.view.open_square("a-primary", 0)
        self.assertEqual([self.view.tree.full_values(item) for item in self.view.tree.get_children()], [("a-primary", "a")])
        self.view.show_grid(); self.view.open_square(None, 0)
        self.assertEqual(len(self.view.tree.get_children()), 2)
        self.view.edit_query()
        self.assertEqual(self.page.mode.get(), "query"); self.assertEqual(self.page.range.get(), "Last 7 days")
        self.assertIn('let who = "a@b.com"; SecurityAlert', self.page.text.get("1.0", "end"))

    def test_the_hunts_folder_is_made_with_how_to_write_one(self):
        self.view.folder = Path(self.temp.name) / "new" / "hunts"
        with patch.object(self.app, "open_path") as opened: self.view.open_folder()
        self.assertEqual(opened.call_args.args[0], self.view.folder)
        self.assertIn("lookback", next(self.view.folder.iterdir()).read_text(encoding="utf-8"))
        self.assertEqual(hunts.load(self.view.folder, self.view.folder), ([], []))  # The note isn't taken for a hunt.

    def test_a_missing_or_wrong_input_is_said_at_its_box_and_nothing_is_sent(self):
        self.open(); self.view.fields["ips"][0].set("999.1.1.1"); self.page.run()
        self.assertIn("isn't an IP address", self.view.about.whole); self.assertFalse(self.app.busy)
        self.assertEqual(str(self.view.fields["ips"][1].cget("style")), "Error.TEntry"); self.assertEqual(self.azure.queries, [])

    def test_what_was_typed_and_each_sides_results_are_kept(self):
        self.open({("a", "SecurityAlert"): table(["Name"], [["one"]])}); self.run_hunt()
        self.page.mode.set("query"); self.assertEqual(self.page.status(self.page.targets["a-primary"])[0], "")
        self.page.mode.set("hunt"); self.assertEqual(self.view.fields["who"][0].get(), "a@b.com"); self.assertTrue(self.view.finished)
        self.app.session = None; self.app.sync_busy(); self.assertEqual(self.view.states, {})  # Signing out clears them.

    def test_a_failure_of_the_whole_run_is_said(self):
        self.open()
        with patch.object(Estate, "az", side_effect=AuthenticationRequired(MFA)): self.run_hunt()
        self.assertIn("The hunt didn't run", self.view.notice.get()); self.assertEqual(self.view.banner.action_button.cget("text"), "Go to Connect")
        self.assertEqual(self.page.cancel, None)

    def test_fits_the_smallest_window_and_the_keyboard_moves_in_the_grid(self):
        self.open({("b", "SecurityAlert"): table(["Name"], [["one"]])}); self.root.deiconify(); roomy_window(self.root)
        self.root.geometry("%dx%d" % (ui.px(1120), ui.px(740))); self.root.update(); self.run_hunt()
        bottom = self.root.winfo_rooty() + self.root.winfo_height()
        for widget in (self.page.run_button, self.view.boxes[1], self.view.grid.canvas, self.view.save_button, self.view.fields["who"][1]):
            self.assertTrue(widget.winfo_ismapped()); self.assertLess(widget.winfo_rooty() + widget.winfo_height(), bottom)
        self.assertGreater(self.view.grid.canvas.winfo_height(), ui.px(140))
        self.assertGreater(self.view.area.canvas.winfo_height(), ui.px(60))  # Both boxes, without scrolling.
        grid = self.view.grid; grid.step(0, 0); grid.step(1, 1)
        self.assertEqual(grid.focus, (1, 1)); grid.step(10**6, 0); self.assertEqual(grid.focus[0], 5)
        self.assertGreater(len(grid.canvas.find_all()), 10)


if __name__ == "__main__":
    unittest.main()
