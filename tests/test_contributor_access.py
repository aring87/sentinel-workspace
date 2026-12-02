"""Activate / Remove Contributor: the service with a recorded Azure CLI session, and its Connect row. Offline only."""
import json
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from sentinel_app import contributor_access as access
from sentinel_app import desktop_app as ui, desktop_backend as backend
from sentinel_app.lighthouse_onboarding import Stop
from test_desktop import P1, SUB, TENANT, WORKSPACE
import test_tenant_access as fakes

ASSIGNMENT = f"/subscriptions/{SUB}/providers/Microsoft.Authorization/roleAssignments/66666666-6666-4666-8666-666666666666"


class Session(fakes.Session):
    """Answers like a signed-in client session: the identity calls, role listing and role assignment changes."""
    def __init__(self, roles=("User Access Administrator",), delete_error=None):
        super().__init__()
        self.roles, self.delete_error = list(roles), delete_error

    def az(self, *args):
        if args[:3] == ("role", "assignment", "list"):
            self.calls.append(args); return [dict(roleDefinitionName=role) for role in self.roles]
        if args[:3] == ("role", "assignment", "create"):
            self.calls.append(args); return dict(id=ASSIGNMENT, principalId=P1)
        if args[:3] == ("role", "assignment", "delete"):
            self.calls.append(args)
            if self.delete_error: raise Stop(self.delete_error)
            return None
        return super().az(*args)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)

    def test_the_check_reads_roles_on_the_subscription_and_changes_nothing(self):
        session = Session()
        review = access.plan(session, WORKSPACE)
        self.assertEqual((review["roles"], review["held"], review["principal"]), (["User Access Administrator"], [], P1))
        listing = next(call for call in session.calls if call[:3] == ("role", "assignment", "list"))
        self.assertEqual(listing[3:], ("--scope", "/subscriptions/" + SUB, "--include-inherited",
                                       "--assignee-object-id", P1, "--fill-principal-name", "false"))
        self.assertFalse([call for call in session.calls if call[2:3] in (("create",), ("delete",))])
        self.assertNotIn("accessToken", json.dumps(review))  # The token is never kept.

    def test_owner_or_contributor_already_held_needs_nothing(self):
        self.assertEqual(access.plan(Session(roles=("Owner",)), WORKSPACE)["held"], ["Owner"])
        review = access.plan(Session(roles=("Contributor", "Reader")), WORKSPACE)
        with self.assertRaisesRegex(Stop, "already has Contributor"):
            access.activate(Session(), review, "acme", self.data)

    def test_an_account_that_cannot_assign_roles_is_told_why(self):
        with self.assertRaisesRegex(Stop, r"can't assign roles on this subscription \(roles here: Reader\)"):
            access.plan(Session(roles=("Reader",)), WORKSPACE)

    def test_activate_assigns_contributor_to_the_reviewed_account_and_records_it(self):
        session = Session()
        record = access.activate(session, access.plan(session, WORKSPACE), "acme", self.data)
        create = next(call for call in session.calls if call[:3] == ("role", "assignment", "create"))
        self.assertEqual(create[3:], ("--assignee-object-id", P1, "--assignee-principal-type", "User",
                                      "--role", "Contributor", "--scope", "/subscriptions/" + SUB))
        self.assertEqual(access.active(self.data, WORKSPACE), [record])
        self.assertEqual(access.active(self.data, tenant=TENANT.upper()), [record])
        self.assertEqual(record["assignment_id"], ASSIGNMENT)

    def test_an_old_check_or_another_account_is_refused(self):
        review = access.plan(Session(), WORKSPACE)
        with self.assertRaisesRegex(Stop, "expired"):
            access.activate(Session(), dict(review, created=time.time() - 3600), "acme", self.data)
        other = Session(); other.token = fakes.token(oid="77777777-7777-4777-8777-777777777777")
        with self.assertRaisesRegex(Stop, "account changed"):
            access.activate(other, review, "acme", self.data)
        self.assertEqual(access.load_records(self.data), [])

    def test_remove_deletes_the_assignment_and_forgets_it(self):
        session = Session()
        record = access.activate(session, access.plan(session, WORKSPACE), "acme", self.data)
        access.remove(session, record, self.data)
        self.assertEqual(session.calls[-1], ("role", "assignment", "delete", "--ids", ASSIGNMENT))
        self.assertEqual(access.load_records(self.data), [])
        gone = Session(delete_error="RoleAssignmentNotFound: The role assignment does not exist.")
        access.save_records(self.data, [record]); access.remove(gone, record, self.data)  # Already gone: removed.
        self.assertEqual(access.load_records(self.data), [])
        with self.assertRaisesRegex(Stop, "doesn't name a role assignment"):
            access.remove(session, dict(record, assignment_id="/subscriptions/other/x"), self.data)


class ConnectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        (self.data / "clients.json").write_text(json.dumps([{"name": "acme", "tenant": TENANT},
                                                            {"name": "bluesage", "tenant": ""}]), encoding="utf-8")
        for p in (patch.object(ui, "DATA", self.data), patch.object(backend, "DATA", self.data),
                  patch.object(ui, "create_handoff", return_value=None)):
            p.start(); self.addCleanup(p.stop)
        self.root = tk.Tk(); self.root.withdraw(); self.app = ui.App(self.root); self.root.update()
        self.addCleanup(self.close)

    def close(self):
        try:
            for timer in self.root.tk.call("after", "info"): self.root.after_cancel(timer)
            self.root.destroy()
        except tk.TclError:
            pass

    def connect(self):
        app = self.app
        app.vars["client_name"].set("acme"); app.last_client = "acme"
        app.session = Session(); app.workspace = dict(WORKSPACE); app.sync_connection(); self.root.update()

    def work(self):
        return patch.object(self.app, "work", side_effect=lambda title, task, done=None, **kw: done(task()))

    def test_the_row_offers_activate_then_remove(self):
        self.connect()
        self.assertTrue(self.app.access_row.winfo_manager())
        self.assertEqual(self.app.access_button.cget("text"), "Activate Contributor")
        self.assertIn("User Access Administrator plus Contributor", self.app.access_text.get())
        with self.work(), patch.object(ui.kit, "confirm", return_value=True) as asked:
            self.app.toggle_contributor()
        self.assertIn("doesn't expire", asked.call_args.args[2])
        self.assertEqual(self.app.access_button.cget("text"), "Remove Contributor")
        self.assertIn("Contributor is active for you", self.app.access_text.get())
        with self.work():
            self.app.toggle_contributor()
        self.assertEqual(access.load_records(self.data), [])
        self.assertEqual(self.app.access_button.cget("text"), "Activate Contributor")

    def test_declining_or_already_holding_assigns_nothing(self):
        self.connect()
        with self.work(), patch.object(ui.kit, "confirm", return_value=False):
            self.app.toggle_contributor()
        self.app.session.roles = ["Owner"]
        with self.work(), patch.object(ui.kit, "alert") as told:
            self.app.toggle_contributor()
        self.assertIn("already has Owner", told.call_args.args[2])
        self.assertFalse([c for c in self.app.session.calls if c[:3] == ("role", "assignment", "create")])

    def test_sign_out_offers_to_remove_it_first(self):
        self.connect()
        with self.work(), patch.object(ui.kit, "confirm", return_value=True):
            self.app.toggle_contributor()
        session = self.app.session
        with patch.object(session, "logout", create=True) as signed_out, self.work(), \
             patch.object(ui.kit, "confirm", return_value=None) as asked:
            self.app.logout()  # Closing the question signs nothing out.
        self.assertEqual(asked.call_args.kwargs["ok"], "Remove and sign out"); signed_out.assert_not_called()
        with patch.object(session, "logout", create=True) as signed_out, self.work(), \
             patch.object(ui.kit, "confirm", return_value=True):
            self.app.logout()
        signed_out.assert_called_once(); self.assertEqual(access.load_records(self.data), [])

    def test_switching_client_reminds_that_it_is_still_active(self):
        self.connect()
        with self.work(), patch.object(ui.kit, "confirm", return_value=True):
            self.app.toggle_contributor()
        self.app.session = None  # The reminder comes from the record, not the sign-in.
        with patch.object(self.app, "flash") as flash:
            self.app.vars["client_name"].set("bluesage"); self.app.client_changed(event=object())
        self.assertIn("Contributor is still active in acme's tenant", flash.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
