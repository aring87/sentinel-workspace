"""The Onboarding tab and the backend run it drives: offline, with in-memory fakes only."""
import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sentinel_app import desktop_app as ui, desktop_backend as backend, onboarding_page as onboarding
from sentinel_app.desktop_backend import Stop
from test_rule_drift import library

TENANT = "11111111-2222-4333-8444-555555555555"
WORKSPACE = dict(tenant_id=TENANT, subscription_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", resource_group="rg-sentinel",
                 workspace_name="law-alpine", workspace_id="99999999-8888-4777-8666-555555555555")
PLAN = "Client tenant:    " + TENANT + "\nREAD-ONLY PLAN. No resources changed. Run again with --apply to onboard."
APPLIED = "Delegation active: 1 assignment(s).\nReview pull request: https://github.com/contoso-soc/detection-as-code/pull/400\n"
SNAPSHOT = {"clients": [dict(name="qrs2", target="qrs2-workspace-gcc"), dict(name="3-14", target="3-14-workspace-commercial"),
                        dict(name="3-14", target="3-14-workspace-gcc"),
                        dict(name="bluesage-logic", target="bluesage-logic-workspace-gcc")]}


class MatchingTests(unittest.TestCase):
    def test_app_names_find_their_library_target(self):
        self.assertEqual(onboarding.library_match("QRS2", SNAPSHOT), "qrs2-workspace-gcc")
        self.assertEqual(onboarding.library_match("Bluesage Logic", SNAPSHOT), "bluesage-logic-workspace-gcc")
        # A client with two workspaces: the name's -gcc suffix picks the GCC one.
        self.assertEqual(onboarding.library_match("3-14-gcc", SNAPSHOT), "3-14-workspace-gcc")
        self.assertEqual(onboarding.library_match("3-14", SNAPSHOT), "3-14-workspace-commercial")
        self.assertIsNone(onboarding.library_match("Alpine Federal-gcc", SNAPSHOT))

    def test_suggested_folder_and_environment_come_from_the_name(self):
        self.assertEqual(onboarding.suggested_folder("Alpine Federal-gcc"), "alpine-federal")
        self.assertEqual(onboarding.suggested_label("Alpine Federal-gcc"), "workspace-gcc")
        self.assertEqual(onboarding.suggested_folder("Proseware.ai-gcc"), "proseware-ai")
        self.assertEqual(onboarding.suggested_label("Litware Energy"), "workspace-commercial")


class OnboardRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        p = patch.object(backend, "DATA", Path(self.temp.name)); p.start(); self.addCleanup(p.stop)
        settings = dict(github_owner="contoso-soc", github_repo="detection-as-code",
                        managing_tenant_id="5f0c2e7a-91d4-4b3e-8a6f-2d7c9b1e4a30",
                        deploy_group_object_id="22222222-2222-4222-8222-222222222222",
                        read_group_object_id="33333333-3333-4333-8333-333333333333",
                        engineer_group_object_id="44444444-4444-4444-8444-444444444444",
                        preview_environment="sentinel-preview", production_environment="sentinel-production",
                        rule_path=onboarding.DEFAULT_RULE, allow_missing_mitre=True)
        self.config = backend.config_from_workspace(WORKSPACE, "alpine-federal", "workspace-gcc", settings)

    def session(self):
        session = unittest.mock.MagicMock(); session.az_exe = "az"; session.gh_exe = "gh"
        return session

    def test_returns_the_summary_and_the_plan_text(self):
        with patch.object(backend, "Onboard") as runner:
            runner.return_value.run.side_effect = lambda: print(PLAN)
            summary, output = backend.onboard_run(self.session(), self.config, False)
        self.assertIn("no cloud resources changed", summary)
        self.assertIn("READ-ONLY PLAN", output)
        with patch.object(backend, "Onboard"):  # full_run keeps returning the summary alone.
            self.assertIn("no cloud resources changed", backend.full_run(self.session(), self.config, False))

    def test_the_output_is_logged_a_line_at_a_time_as_it_is_printed(self):
        session = self.session()
        def run():
            print("Client tenant:    " + TENANT)
            self.assertEqual(session.log.call_args_list[-1].args, ("Client tenant:    " + TENANT,))  # Before the run ends.
            print(""); print("READ-ONLY PLAN. No resources changed.", end="")
        with patch.object(backend, "Onboard") as runner:
            runner.return_value.run.side_effect = run
            backend.onboard_run(session, self.config, False)
        logged = [c.args[0] for c in session.log.call_args_list]
        self.assertEqual(logged[-2:], ["Client tenant:    " + TENANT, "READ-ONLY PLAN. No resources changed."])

    def test_a_stopped_run_carries_its_output_and_reason(self):
        def stop():
            print("Client tenant:    " + TENANT); raise Stop("The signed-in account needs Owner or User Access Administrator")
        with patch.object(backend, "Onboard") as runner:
            runner.return_value.run.side_effect = stop
            with self.assertRaises(Stop) as caught:
                backend.onboard_run(self.session(), self.config, True)
        text = str(caught.exception)
        self.assertTrue(text.startswith("Client tenant:"))
        self.assertIn("STOPPED: The signed-in account needs Owner", text)
        self.assertIn("finished steps are skipped", text)


class GitHubNotFoundTests(unittest.TestCase):
    REPO = "repos/contoso-soc/detection-as-code"
    NOT_FOUND = "gh: Not Found (HTTP 404)"

    def cli(self, visible):
        """A DesktopCLI whose GitHub CLI is signed in as aring87; ``visible`` says whether it can see the repository."""
        def execute(executable, args, data=None):
            if args[:2] == ["api", "user"]: return SimpleNamespace(returncode=0, stdout="aring87\n", stderr="")
            if args[:2] == ["api", self.REPO] and visible: return SimpleNamespace(returncode=0, stdout="x\n", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr=self.NOT_FOUND)
        session = unittest.mock.MagicMock(); session.az_exe = "az"; session.gh_exe = "gh"
        session.execute.side_effect = execute
        return backend.DesktopCLI(session, False), session

    def test_a_repository_the_account_cannot_see_names_the_account(self):
        cli, session = self.cli(visible=False)
        with self.assertRaises(Stop) as caught: cli.gh("GET", self.REPO)
        self.assertEqual(str(caught.exception), "GitHub CLI is signed in as aring87, which can't see "
                         "contoso-soc/detection-as-code. Switch GitHub CLI to an account that can (gh auth switch), "
                         "then try again.")
        self.assertEqual(session.log.call_args_list[0].args, ("Checking: GitHub GET " + self.REPO,))

    def test_something_missing_in_a_visible_repository_keeps_github_s_message(self):
        cli, _ = self.cli(visible=True)
        with self.assertRaises(Stop) as caught: cli.gh("GET", self.REPO + "/environments/sentinel-preview")
        self.assertEqual(str(caught.exception), self.NOT_FOUND)


class OnboardingPageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        (self.data / "clients.json").write_text(json.dumps([
            {"name": "acme", "tenant": ""}, {"name": "Alpine Federal-gcc", "tenant": TENANT},
            {"name": "Litware Energy", "tenant": ""}]), encoding="utf-8")
        for p in (patch.object(ui, "DATA", self.data), patch.object(backend, "DATA", self.data),
                  patch.object(ui, "create_handoff", return_value=None),
                  patch.object(onboarding, "onboard_run", side_effect=AssertionError("Azure or GitHub change"))):
            p.start(); self.addCleanup(p.stop)
        self.root = tk.Tk(); self.root.withdraw(); self.app = ui.App(self.root); self.root.update()
        self.app.settings.update(github_owner="contoso-soc", github_repo="detection-as-code",
                                 managing_tenant_id="5f0c2e7a-91d4-4b3e-8a6f-2d7c9b1e4a30",
                                 deploy_group_object_id="22222222-2222-4222-8222-222222222222",
                                 read_group_object_id="33333333-3333-4333-8333-333333333333",
                                 engineer_group_object_id="44444444-4444-4444-8444-444444444444",
                                 preview_environment="sentinel-preview", production_environment="sentinel-production")
        self.page = self.app.onboarding_page
        self.addCleanup(self.close)

    def close(self):
        try:
            for timer in self.root.tk.call("after", "info"): self.root.after_cancel(timer)
            self.root.destroy()
        except tk.TclError:
            pass

    def open(self):
        self.app.catalog_page.snapshot = library(); self.app.catalog_page.render()
        self.app.show_page("onboarding"); self.root.update()

    def names(self):
        return [self.page.tree.item(i, "values")[0] for i in self.page.tree.get_children()]

    def choose(self, name):
        item = next(i for i in self.page.tree.get_children() if self.page.rows[int(i)][0] == name)
        self.page.tree.selection_set(item); self.page.selected(); self.root.update()

    def connect(self, name="Alpine Federal-gcc"):
        self.app.vars["client_name"].set(name); self.app.session = object(); self.app.workspace = dict(WORKSPACE)
        self.page.update()

    def run_step(self, apply, output, confirm=True):
        with patch.object(onboarding, "onboard_run", return_value=("done", output)) as run, \
             patch.object(onboarding.kit, "confirm", return_value=confirm) as asked, \
             patch.object(self.app, "work", side_effect=lambda title, task, done, **kw: done(task())):
            self.page.run(apply)
        return run, asked

    def test_is_the_second_tab_and_lists_the_clients_not_in_the_library(self):
        self.assertEqual(ui.PAGES.index("onboarding"), 1)  # Right after Connect.
        self.assertTrue(self.root.bind("<Control-Key-2>"))
        self.open()
        self.assertEqual(sorted(self.names()), ["Alpine Federal-gcc", "Litware Energy"])  # acme is in the library.
        self.assertIn("3 clients", self.page.list_card.subtitle_var.get())
        self.page.filter.set("all"); self.root.update()
        self.assertEqual(sorted(self.names()), ["Alpine Federal-gcc", "Litware Energy", "acme"])

    def test_a_chosen_client_suggests_its_file_and_waits_for_sign_in(self):
        self.open(); self.choose("Alpine Federal-gcc")
        self.assertEqual((self.page.folder.get(), self.page.environment.get()), ("alpine-federal", "GCC"))
        self.assertEqual(self.page.path.get(), "clients/alpine-federal/alpine-federal-workspace-gcc.yml")
        self.assertIn("Sign in to Alpine Federal-gcc on Connect", self.page.signin_text.get())
        self.assertEqual(str(self.page.check_button.cget("state")), "disabled")
        self.page.signin_button.invoke(); self.root.update()
        self.assertEqual((self.app.current_page(), self.app.vars["client_name"].get()), ("connect", "Alpine Federal-gcc"))

    def test_check_then_onboard_opens_the_pull_request(self):
        self.open(); self.choose("Alpine Federal-gcc"); self.connect()
        self.assertIn("law-alpine is selected", self.page.signin_text.get())
        self.assertEqual(str(self.page.onboard_button.cget("state")), "disabled")  # Check first.
        run, _ = self.run_step(False, PLAN)
        config = run.call_args.args[1]
        self.assertEqual((config["client"], config["workspace_label"], config["initial_rule_path"]),
                         ("alpine-federal", "workspace-gcc", onboarding.DEFAULT_RULE))
        self.assertFalse(run.call_args.args[2])
        self.assertIn("READ-ONLY PLAN", self.page.plan.get("1.0", "end"))
        self.assertEqual(str(self.page.onboard_button.cget("state")), "normal")
        _, asked = self.run_step(True, APPLIED, confirm=False)  # Declined: nothing runs.
        self.assertIn("Lighthouse delegation", asked.call_args.args[2])
        self.assertIsNone(self.page.pull_request)
        run, _ = self.run_step(True, APPLIED)
        self.assertTrue(run.call_args.args[2])
        self.assertEqual(self.page.pull_request, "https://github.com/contoso-soc/detection-as-code/pull/400")
        self.assertEqual(str(self.page.pr_button.cget("state")), "normal")
        self.assertIn("onboarded", self.page.notice.get())

    def test_changing_the_file_after_check_asks_for_another_check(self):
        self.open(); self.choose("Alpine Federal-gcc"); self.connect(); self.run_step(False, PLAN)
        self.page.environment.set("Commercial")
        self.assertEqual(self.page.path.get(), "clients/alpine-federal/alpine-federal-workspace-commercial.yml")
        self.assertIsNone(self.page.reviewed)
        self.assertEqual(str(self.page.onboard_button.cget("state")), "disabled")
        self.assertIn("Check again", self.page.notice.get())

    def test_a_stopped_check_names_the_reason(self):
        self.open(); self.choose("Alpine Federal-gcc"); self.connect()
        with patch.object(onboarding, "onboard_run", side_effect=Stop(PLAN + "\nSTOPPED: Sign in to the CLIENT tenant.")), \
             patch.object(self.app, "work", side_effect=lambda title, task, done, **kw: done(task())):
            self.page.run(False)
        self.assertEqual(self.page.notice.get(), "Stopped: Sign in to the CLIENT tenant. The details are at the end of the plan.")
        self.assertIsNone(self.page.reviewed)

    def test_sign_in_again_keeps_the_page_and_says_when_it_is_back(self):
        self.open(); self.choose("Alpine Federal-gcc"); self.connect()
        self.assertTrue(self.page.again_button.winfo_manager())
        with patch.object(self.app, "login") as login:
            self.page.again_button.invoke()
        login.assert_called_once_with()
        self.assertEqual(self.app.current_page(), "onboarding")  # Nothing switches to Connect.
        self.assertIn("Signing in to Alpine Federal-gcc again", self.page.notice.get())
        self.app.workspace = None; self.page.sync()  # The old session is signed out first.
        self.assertFalse(self.page.again_button.winfo_manager())
        self.app.workspace = dict(WORKSPACE); self.page.sync()  # Signed in, the same workspace selected again.
        self.assertEqual(self.page.notice.get(), "Signed in to Alpine Federal-gcc again. Select Check.")
        self.assertEqual(str(self.page.check_button.cget("state")), "normal")

    def test_a_check_refused_for_missing_access_offers_sign_in_again(self):
        self.open(); self.choose("Alpine Federal-gcc"); self.connect()
        refused = (PLAN + "\nSTOPPED: Azure refused deployment validation on this subscription.\n"
                   'Original Azure error: ERROR: {"code": "AuthorizationFailed", "message": "... please refresh your credentials."}')
        with patch.object(onboarding, "onboard_run", side_effect=Stop(refused)), \
             patch.object(self.app, "work", side_effect=lambda title, task, done, **kw: done(task())):
            self.page.run(False)
        self.assertIn("select Sign in again, then Check", self.page.notice.get())
        self.assertEqual(self.page.banner.action_button.cget("text"), "Sign in again")
        with patch.object(self.app, "login") as login:
            self.page.banner.action_button.invoke()
        login.assert_called_once_with()
        # Any other stop offers no sign-in.
        with patch.object(onboarding, "onboard_run", side_effect=Stop(PLAN + "\nSTOPPED: Target already exists.")), \
             patch.object(self.app, "work", side_effect=lambda title, task, done, **kw: done(task())):
            self.page.run(False)
        self.assertIsNone(self.page.banner.action_button)

    def activity(self, box):
        self.app.poll()
        return box.get("1.0", "end")

    def run_live(self, task):
        """Run a check through the app's real worker (on this thread) with ``task`` standing in for onboard_run."""
        with patch.object(onboarding, "onboard_run", side_effect=task), \
             patch.object(ui.threading.Thread, "start", lambda thread: thread.run()):
            self.page.run(False)
        self.app.poll()

    def test_onboarding_activity_shows_on_onboarding_and_connect_keeps_its_own(self):
        self.open(); self.choose("Alpine Federal-gcc"); self.connect()
        self.app.log("Switched from acme to Alpine Federal-gcc.", "connect")
        def check(session, config, apply):
            self.app.log("Checking: az account show")  # The backend's progress, from the worker thread.
            return "done", PLAN
        self.run_live(check)
        here, connect = self.activity(self.page.logbox), self.activity(self.app.logbox)
        self.assertIn("Checking Alpine Federal-gcc…", here); self.assertIn("Checking: az account show", here)
        self.assertNotIn("Switched from acme", here)
        self.assertIn("Switched from acme", connect)
        self.assertNotIn("Checking", connect)
        self.assertEqual(self.app.current_page(), "onboarding")

    def test_a_stopped_run_logs_its_reason_once(self):
        self.open(); self.choose("Alpine Federal-gcc"); self.connect()
        def stop(session, config, apply): raise Stop(PLAN + "\nSTOPPED: Sign in to the CLIENT tenant.")
        self.run_live(stop)
        here = self.activity(self.page.logbox)
        self.assertIn("Onboarding Alpine Federal-gcc: STOPPED: Sign in to the CLIENT tenant.", here)
        self.assertNotIn("READ-ONLY PLAN", here)  # The run's output was logged as it printed; the plan box has it.
        self.assertIn("READ-ONLY PLAN", self.page.plan.get("1.0", "end"))
        self.assertNotIn("STOPPED", self.activity(self.app.logbox))

    def test_sign_in_again_is_noted_in_onboarding_activity(self):
        self.open(); self.choose("Alpine Federal-gcc"); self.connect()
        with patch.object(self.app, "login"): self.page.again_button.invoke()
        self.app.workspace = None; self.page.sync()
        self.app.workspace = dict(WORKSPACE); self.page.sync()
        here = self.activity(self.page.logbox)
        self.assertIn("Signing in to Alpine Federal-gcc again. The sign-in steps are in Session activity on Connect.", here)
        self.assertIn("Signed in to Alpine Federal-gcc again; workspace law-alpine is selected.", here)

    def test_another_clients_sign_in_does_not_count(self):
        self.open(); self.choose("Litware Energy"); self.connect("Alpine Federal-gcc")
        self.assertIn("Sign in to Litware Energy on Connect", self.page.signin_text.get())
        self.assertEqual(str(self.page.check_button.cget("state")), "disabled")


if __name__ == "__main__":
    unittest.main()
