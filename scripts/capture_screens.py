"""Drive the desktop app through every screen and dialog with sample data and save a
PNG of each, for design reviews and documentation.

    py scripts\\capture_screens.py <output-folder>

The app runs for real (Windows only) but with its data folder redirected to a temporary
directory and every Azure and GitHub call replaced, so nothing on this PC or in any
tenant or repository is read or changed. Each window is rendered with PrintWindow, so
only the app's own pixels are ever captured, whatever else is on the screen.
"""
import ctypes
import json
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from ctypes import wintypes
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-2))  # System aware, as main() is.
except (AttributeError, OSError):
    pass

import tkinter as tk  # noqa: E402
from sentinel_app import desktop_app as ui  # noqa: E402
from sentinel_app import desktop_backend as backend  # noqa: E402
from sentinel_app import catalog_page, query_runner, rule_builder_page  # noqa: E402
from sentinel_app import ui_kit as kit  # noqa: E402
from sentinel_app import advice  # noqa: E402
from sentinel_app import support_tools as support  # noqa: E402
from sentinel_app import rule_tuning  # noqa: E402
from sentinel_app.repository_catalog import catalog  # noqa: E402
from sentinel_app.gov_onboarding import GOV_CLOUD  # noqa: E402
from sentinel_app.gov_onboarding_dialog import GovOnboardingDialog  # noqa: E402
from sentinel_app.rule_review_dialog import ReviewDialog  # noqa: E402
from sentinel_app.assignment_dialog import AssignmentDialog  # noqa: E402
from sentinel_app.preview_dialog import PreviewDialog  # noqa: E402
from sentinel_app import log_analytics  # noqa: E402
from sentinel_app.duplicate_dialog import DuplicateDialog  # noqa: E402
from sentinel_app import duplicate_workflow  # noqa: E402
from sentinel_app.workflow_history_dialog import WorkflowHistoryDialog  # noqa: E402
from sentinel_app.review_history import ReviewHistoryDialog  # noqa: E402
from test_desktop import WORKSPACE, TENANT, SUB, WS  # noqa: E402
from test_rule_drafts import valid_form  # noqa: E402

user32, gdi32, dwm = ctypes.windll.user32, ctypes.windll.gdi32, ctypes.windll.dwmapi
PW_RENDERFULLCONTENT, DWMWA_EXTENDED_FRAME_BOUNDS = 2, 9


# ----------------------------------------------------------------- capture
class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


def window_bounds(hwnd):
    """The visible frame of a window, without the invisible resize borders."""
    rect = wintypes.RECT()
    if dwm.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)) != 0:
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def png(width, height, rgb_rows):
    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + row for row in rgb_rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def capture(hwnd, path):
    """Render ``hwnd`` into a bitmap with PrintWindow and save it as a PNG, cropped to the
    visible frame. Nothing is read from the screen, so other windows never appear."""
    rect = wintypes.RECT(); user32.GetWindowRect(hwnd, ctypes.byref(rect))
    full_w, full_h = rect.right - rect.left, rect.bottom - rect.top
    x, y, w, h = window_bounds(hwnd)
    left, top = x - rect.left, y - rect.top
    screen = user32.GetDC(0)
    memory = gdi32.CreateCompatibleDC(screen)
    bitmap = gdi32.CreateCompatibleBitmap(screen, full_w, full_h)
    gdi32.SelectObject(memory, bitmap)
    user32.PrintWindow(hwnd, memory, PW_RENDERFULLCONTENT)
    info = BITMAPINFOHEADER(); info.biSize = ctypes.sizeof(info); info.biWidth = full_w; info.biHeight = -full_h
    info.biPlanes = 1; info.biBitCount = 32; info.biCompression = 0
    buffer = ctypes.create_string_buffer(full_w * full_h * 4)
    gdi32.GetDIBits(memory, bitmap, 0, full_h, buffer, ctypes.byref(info), 0)
    gdi32.DeleteObject(bitmap); gdi32.DeleteDC(memory); user32.ReleaseDC(0, screen)
    data = buffer.raw
    rows = []
    for row in range(top, top + h):
        line = data[(row * full_w + left) * 4:(row * full_w + left + w) * 4]
        rows.append(bytes(b for pixel in zip(line[2::4], line[1::4], line[0::4]) for b in pixel))
    Path(path).write_bytes(png(w, h, rows))


def settle(root, ms=350):
    deadline = time.time() + ms / 1000
    while time.time() < deadline:
        root.update(); time.sleep(0.02)


class Shots:
    def __init__(self, root, folder):
        self.root, self.folder = root, Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)

    def take(self, window, name):
        try: window.attributes("-topmost", True)
        except tk.TclError: pass
        window.lift(); window.update_idletasks()
        settle(self.root)
        capture(int(window.wm_frame(), 16), self.folder / (name + ".png"))
        print("captured", name)


# ----------------------------------------------------------------- sample data
def rule(name, display, enabled, severity, kind="Scheduled", **props):
    base = dict(displayName=display, enabled=enabled, severity=severity,
                description="Detects " + display.lower() + " across sign-in and audit telemetry, correlating the actor, "
                            "the target resource and the originating IP so the analyst can triage quickly.",
                query='SigninLogs\n| where ResultType != "0"\n| summarize Attempts = count() by UserPrincipalName, IPAddress\n| where Attempts > 20',
                queryFrequency="PT1H", queryPeriod="PT4H", triggerOperator="GreaterThan", triggerThreshold=0,
                tactics=["InitialAccess", "CredentialAccess"], techniques=["T1110", "T1078"],
                lastModifiedUtc="2026-10-28T14:12:00Z")
    base.update(props)
    return dict(name=name, kind=kind, id="/subscriptions/" + SUB + "/rules/" + name, properties=base)


RULES = [rule("r1", "Brute force against Entra ID accounts", True, "High"),
         rule("r2", "Impossible travel sign-in", True, "Medium"),
         rule("r3", "Mass download from SharePoint", False, "Medium"),
         rule("r4", "New global administrator added", True, "High", kind="NRT", queryFrequency=None, queryPeriod=None),
         rule("r5", "Rare process launched by Office application", None, "Low"),
         rule("r6", "Legacy authentication protocol used", True, "Informational"),
         rule("r7", "Suspicious inbox forwarding rule", False, "High"),
         rule("r8", "Anomalous Azure resource deployment", True, "Low"),
         rule("r9", "Password spray detected by Identity Protection", True, "High", kind="Fusion"),
         rule("r10", "Multiple failed MFA challenges", True, "Medium"),
         # Made in the portal: a GUID like any real rule, and not in the library, so Drift offers Add to library.
         rule("6b1d2c3e-4f50-4a61-8b72-9c83d4e5f601", "Sign-in from a country new to the user", True, "Medium",
              subTechniques=[], suppressionDuration="PT5H", suppressionEnabled=False,
              incidentConfiguration=dict(createIncident=True, groupingConfiguration=dict(
                  enabled=False, reopenClosedIncident=False, lookbackDuration="PT5M", matchingMethod="AllEntities",
                  groupByEntities=[], groupByAlertDetails=[], groupByCustomDetails=[])),
              eventGroupingSettings=dict(aggregationKind="SingleAlert"))]


def library():
    # The IDs match the sample workspace rules (RULES), so Drift has something to compare: acme's
    # target is the connected workspace and raises one rule's severity; MFA fatigue isn't deployed yet.
    rules = {"brute-force": ("r1", "Brute force against Entra ID accounts", "High", True),
             "impossible-travel": ("r2", "Impossible travel sign-in", "Medium", True),
             "inbox-forwarding": ("r7", "Suspicious inbox forwarding rule", "High", False),
             # In the library and live in acme's workspace, but not assigned to acme: Drift can assign them together.
             "mass-download": ("r3", "Mass download from SharePoint", "Medium", False),
             "failed-mfa": ("r10", "Multiple failed MFA challenges", "Medium", True),
             "mfa-fatigue": ("44444444-1111-4111-8111-111111111111", "MFA fatigue push notifications", "Medium", True)}
    files = {}
    for slug, (rule_id, name, severity, enabled) in rules.items():
        files["rules/sentinel/" + slug + ".yml"] = json.dumps(dict(
            id=rule_id, name=name, severity=severity, enabled=enabled)).encode()
    acme = [dict(path="rules/sentinel/brute-force.yml"),
            dict(path="rules/sentinel/impossible-travel.yml", overrides=dict(severity="High")),
            dict(path="rules/sentinel/mfa-fatigue.yml")]
    for client, azure, enabled, assigned in (
            ("acme", dict(workspace_name=WORKSPACE["workspace_name"], workspace_id=WS), True, acme),
            ("bluesage", dict(workspace_name="bluesage-sentinel"), True, ["brute-force"]),
            ("fabrikam", dict(workspace_name="fabrikam-law"), False, ["inbox-forwarding", "brute-force"]),
            ("northwind", dict(workspace_name="northwind-prod"), True, [])):
        target = dict(version=1, target=client + "-primary", client=client, enabled=enabled, azure=azure,
                      rules=[item if isinstance(item, dict) else dict(path="rules/sentinel/" + item + ".yml")
                             for item in assigned])
        files["clients/" + client + "/workspace.yml"] = json.dumps(target).encode()
    snapshot = catalog(files, "contoso-soc/detection-as-code / main", "9f3c2a1", identity="analyst")
    snapshot.update(repository="contoso-soc/detection-as-code", private=True, can_push=True,
                    loaded_at="2026-11-02T14:20:00Z", source="contoso-soc/detection-as-code / main")
    return snapshot


def duplicate_report():
    """A finished audit run's reports, as the duplicate workflow uploads them (the CSV the script writes)."""
    import csv, io
    rows = [("acme-primary", "brute-force", "Brute force against Entra ID accounts (old)", True, "name+similar", "0.97", "disable"),
            ("acme-primary", "brute-force", "Brute Force Against Entra ID Accounts", False, "name", "", "already disabled"),
            ("acme-primary", "impossible-travel", "Impossible travel - copy", True, "similar", "0.92", "review: similar query only"),
            ("acme-primary", "mfa-fatigue", "MFA fatigue push notifications", True, "name", "", "skip: repo rule missing here"),
            ("bluesage-primary", "brute-force", "Entra brute force (Content hub)", True, "template", "", "disable"),
            ("bluesage-primary", "brute-force", "Brute force against Entra ID accounts", True, "name+similar", "1.00",
             "skip: enabled repo rule, change it in git")]
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=duplicate_workflow.FIELDS); writer.writeheader()
    for index, (target, slug, name, enabled, match, similarity, action) in enumerate(rows):
        writer.writerow(dict(target=target, repo_rule="rules/sentinel/" + slug + ".yml", repo_rule_id="r1",
                             repo_copy="enabled", dup_rule_id=f"{index:08x}-0000-4000-8000-000000000000", dup_name=name,
                             dup_enabled=str(enabled), dup_managed_by="rules/sentinel/x.yml" if "git" in action else "",
                             match=match, similarity=similarity, action=action))
    files = {"rule-duplicates.csv": out.getvalue().encode(), "rule-duplicates.xlsx": b""}
    name, parsed = duplicate_workflow.main_report(files)
    return dict(files=files, name=name, artifact="duplicate-reports-audit-42", **parsed)


class Session:
    """Stands in for a signed-in Azure CLI session; nothing is called."""
    signed_in = True
    cloud = "AzureCloud"
    account = {"user": {"name": "analyst@example.com"}}


TUNING_QUERY = """let window = 4h;
SigninLogs
| where TimeGenerated > ago(window)
| where ResultType in ("50126", "50053")
| summarize Failures = count(), Apps = make_set(AppDisplayName, 10) by UserPrincipalName, IPAddress
| where Failures >= 20"""

TEST_COLUMNS = ["TimeGenerated", "UserPrincipalName", "IPAddress", "ResultType", "Attempts"]
TEST_SYNTAX_ERROR = ('ERROR: Bad Request({"error":{"message":"The request had some invalid properties","code":'
                     '"BadArgumentError","innererror":{"code":"SyntaxError","message":"A recognition error occurred '
                     'in the query.","innererror":{"code":"SYN0002","message":"Query could not be parsed at \'wher\' '
                     'on line [2,2]","line":2,"pos":2,"token":"wher"}}}})')


def test_rows():
    people = ["adele.vance", "alex.wilber", "diego.siciliani", "grady.archie", "isaiah.langer", "megan.bowen"]
    return [["2026-11-09T%02d:%02d:00Z" % (8 + index // 4, (index * 13) % 60), people[index % 6] + "@contoso.com",
             "203.0.113.%d" % (20 + index * 7), "50126", str(24 + index * 3)] for index in range(12)]


# Query clients: a library whose clients answer the same query differently.
QUERY_CLIENTS = (  # (client, workspace, enabled, how many rows it answers with, or Azure's error)
    ("acme", "law-example-sentinel", True, 12), ("bluesage", "bluesage-sentinel", True, 160),
    ("contoso-retail", "law-contoso-retail", True, 0),
    ("fabrikam-gcch", "law-fabrikam-gov", True, "gov"), ("litware", "law-litware", True,
     'ERROR: Forbidden({"error":{"message":"The provided credentials have insufficient access to perform the requested '
     'operation","code":"InsufficientAccessError","correlationId":"00000000-0000-4000-8000-000000000000"}})'),
    ("northwind", "northwind-prod", True,
     'ERROR: Bad Request({"error":{"message":"The request had some invalid properties","code":"BadArgumentError",'
     '"innererror":{"code":"SemanticError","message":"A semantic error occurred.","innererror":{"code":"SEM0100",'
     '"message":"Failed to resolve table or column expression named \'SigninLogs\'"}}}})'),
    ("proseware", "law-proseware", False, 3))
CLIENT_QUERY = ('SigninLogs\n| where ResultType != "0"\n| summarize Attempts = count() by UserPrincipalName, IPAddress\n'
                '| where Attempts > 20\n| order by Attempts desc')


def query_library():
    files = {}
    for index, (client, workspace, enabled, answer) in enumerate(QUERY_CLIENTS):
        azure = dict(workspace_name=workspace, workspace_id=f"{index:08d}-7777-4777-8777-777777777777",
                     subscription_id=SUB if index != 4 else "44444444-4444-4444-8444-444444444444")
        if answer == "gov": azure["cloud"] = GOV_CLOUD
        files["clients/" + client + "/workspace.yml"] = json.dumps(dict(
            version=1, target=client + "-primary", client=client, enabled=enabled, azure=azure, rules=[])).encode()
    return catalog(files, "contoso-soc/detection-as-code / main", "9f3c2a1", identity="analyst")


class QuerySession(Session):
    """Answers each client's query from QUERY_CLIENTS. While ``hold`` is set, the third client on waits for it."""

    def __init__(self, folder):
        self.folder, self.hold = Path(folder), None

    def refresh_subscriptions(self): return [{"id": SUB, "tenantId": TENANT, "name": "Example"}]

    def az(self, *args, timeout=None, cancel=None):
        if args[0] == "rest": return {"data": []}  # Azure Resource Graph: no workspace the library doesn't have.
        return {"name": "AzureCloud"} if args[:2] == ("cloud", "show") else {"accessToken": "sample"}

    def send(self, url, token, payload, timeout):
        """In place of log_analytics.post."""
        index = int(url.split("/workspaces/")[1][:8])
        answer = QUERY_CLIENTS[index][3]
        if self.hold is not None and index > 1: self.hold.wait(30)
        if isinstance(answer, str): return 400, {}, answer
        people = [row[1:3] + [int(row[4])] for row in test_rows()]
        rows = [people[row % len(people)][:2] + [90 - row % 70] for row in range(answer)]
        return 200, {}, sample_answer(("UserPrincipalName", "IPAddress", "Attempts"), rows)


def sample_answer(columns, rows):
    return json.dumps({"tables": [{"name": "PrimaryResult", "columns": [{"name": name} for name in columns], "rows": rows}]})


def answer_with(send):
    """Every Log Analytics query is answered by ``send`` for as long as this patch is on."""
    return patch.object(log_analytics.LogAnalytics.__init__, "__defaults__", (None, None, send))


ALERT_COLUMNS = ("Title", "Alerts", "FirstSeen", "LastSeen", "Severity", "Products", "Accounts", "Addresses", "Domains", "Hashes")
ALERTS = (  # (title, severity, product, at every nth client)
    ("Suspicious inbox manipulation rule", 2, "Microsoft Defender for Cloud Apps", 13), ("User added to privileged role", 3, "Azure Sentinel", 17),
    ("Unfamiliar sign-in properties", 2, "Microsoft Entra ID Protection", 5), ("Impossible travel activity", 2, "Microsoft Defender for Cloud Apps", 9),
    ("Malware was detected and blocked", 0, "Microsoft Defender for Endpoint", 4), ("MFA method removed for an admin account", 3, "Azure Sentinel", 58),
    ("Password spray against several accounts", 3, "Azure Sentinel", 39), ("Email messages containing malicious URL removed after delivery", 0,
                                                                      "Microsoft Defender for Office 365", 7), ("Rare application consent", 1, "Azure Sentinel", 31))


def sample_alerts(index):
    rows = []
    for number, (title, severity, product, every) in enumerate(ALERTS):
        if index % every != every // 2: continue
        last = datetime.now(timezone.utc) - timedelta(minutes=7 * number + index)
        stamp = last.strftime("%Y-%m-%dT%H:%M:%SZ")
        rows.append([title, 1 + index % 4, stamp, stamp, severity, json.dumps([product]), json.dumps([f"admin@client{index}.example"]),
                     json.dumps(["203.0.113.77"]), None, None])
    return rows


class HuntSession(QuerySession):
    """117 clients. One alert fired at nine of them, some send no alerts at all, and one refuses the sign-in."""

    ALERT = "Suspicious inbox manipulation rule"

    def send(self, url, token, payload, timeout):
        index, query = int(url.split("/workspaces/")[1][:8]), payload["query"]
        if self.hold is not None and index > 40: self.hold.wait(30)
        if index == 23: return 400, {}, QUERY_CLIENTS[4][3]
        if query.startswith("Usage"):
            return 200, {}, sample_answer(("DataType", "MB"), [["SigninLogs", 9]] + ([["SecurityAlert", 1], ["SecurityIncident", 1]] if index % 19 else []))
        if query.startswith("let Latest"): return 200, {}, sample_answer(ALERT_COLUMNS, sample_alerts(index) if index % 19 else [])
        if index % 13 != 6: return 200, {}, sample_answer(("TimeGenerated",), [])
        count, day = 1 + index % 4, "2026-12-22T0%d:14:00Z"
        if "mv-expand" in query:
            return 200, {}, sample_answer(("Kind", "Value", "Alerts"), [["ip", "203.0.113.77", count], ["account", f"finance@client{index}.example", count]])
        if "SecurityIncident" in query: return 200, {}, sample_answer(("Title", "Severity", "Status"), [[self.ALERT, "Medium", "New"]] * count)
        return 200, {}, sample_answer(("TimeGenerated", "AlertName", "AlertSeverity", "ProductName", "CompromisedEntity"), [
            [day % row, self.ALERT, "Medium", "Microsoft Defender for Cloud Apps", f"finance@client{index}.example"] for row in range(count)])


def hunt_library():
    files = {f"clients/client-{index:03d}/workspace.yml": json.dumps(dict(
        version=1, target=f"client-{index:03d}", client=f"client-{index:03d}", enabled=True, rules=[], azure=dict(
            workspace_name=f"law-client-{index:03d}", workspace_id=f"{index:08d}-7777-4777-8777-777777777777", subscription_id=SUB))).encode()
        for index in range(1, 118)}
    return catalog(files, "contoso-soc/detection-as-code / main", "9f3c2a1", identity="analyst")


def capture_hunt(app, shot, folder):
    """A hunt for one alert at 117 clients: ready, running, the grid, and one query's rows from every client with hits."""
    root, page, view = app.root, app.query_page, app.query_page.hunt
    before = app.session, app.catalog_page.snapshot, app.subscriptions_listed
    session = app.session = HuntSession(folder); app.subscriptions_listed = False
    app.catalog_page.snapshot = hunt_library(); page.mode.set("query"); app.show_page("query"); page.update()
    def finish():
        for _ in range(1200):
            settle(root, 50)
            if not app.busy: return
        raise RuntimeError("The sample hunt didn't finish.")
    with answer_with(session.send), patch.object(log_analytics.Pace, "delay", return_value=0):
        finish(); page.mode.set("alerts"); settle(root); finish(); shot(root, "60-alerts")
        view_alerts = page.alerts
        view_alerts.tree.selection_set(next(item for item, alert in view_alerts.rows.items() if alert["title"] == "User added to privileged role"))
        settle(root); shot(root, "61-alert-chosen"); page.run(); settle(root); finish(); shot(root, "62-alert-hunt")
        page.selected = set(page.known); page.mode.set("hunt"); view.box.current([hunt["name"] for hunt in view.hunts].index("Same alert across clients"))
        view.pick()
        view.fields["alert"][0].set(session.ALERT); settle(root); shot(root, "56-hunt-ready")
        session.hold = threading.Event(); page.run(); settle(root, 1500); shot(root, "57-hunt-running"); session.hold.set(); finish()
    app.status.set("Ready."); app.activity_badge.set("Ready", "success"); shot(root, "58-hunt-results")
    view.open_square(None, 0); settle(root); shot(root, "59-hunt-rows"); view.show_grid()
    page.mode.set("query"); app.session, app.catalog_page.snapshot, app.subscriptions_listed = before; page.update()


def capture_query(app, shot, folder, wide=False):
    """Query clients: ready to run, running, cancelled, the combined results, and one client's explanation."""
    root, page, before = app.root, app.query_page, (app.session, app.catalog_page.snapshot, app.subscriptions_listed)
    def finish():
        for _ in range(200):
            settle(root, 50)
            if not app.busy: return
        raise RuntimeError("The sample query didn't finish.")
    session = app.session = QuerySession(folder); app.subscriptions_listed = True
    answers = answer_with(session.send); answers.start()
    app.catalog_page.snapshot = query_library(); page.mode.set("query"); app.show_page("query"); page.update()
    kit.set_text(page.text, CLIENT_QUERY); page.check_kql(); settle(root)
    if not wide:
        shot(root, "50-query-ready")
        session.hold = threading.Event(); page.run(); settle(root, 900); shot(root, "51-query-running")
        page.stop(); finish(); shot(root, "52-query-cancelled"); session.hold.set(); session.hold = None
    page.run(); finish(); app.status.set("Ready."); app.activity_badge.set("Ready", "success")
    shot(root, "54-query-results-wide" if wide else "53-query-results")
    if not wide:
        item = next(item for item, target in page.visible.items() if target == "litware-primary")
        page.clients.focus(item); page.clients.selection_set(item); page.offer_details()
        def explain():
            window = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel) and w.winfo_viewable())
            shot(window, "55-query-client-details"); window.destroy()
        root.after(300, explain); page.show_details()  # Waits until explain() closes it.
    answers.stop()
    app.session, app.catalog_page.snapshot, app.subscriptions_listed = before; page.update()


def fail_github(self, repository, progress=None):
    raise RuntimeError("GitHub read failed (HTTP 404): repository not found or no access.")


# Check this PC and Copy support info: the tools' answers, so Azure CLI and GitHub CLI never run, and an
# update folder that is never opened.
SHARE = "\\\\fileserver\\SOC\\Sentinel Workspace"
LATEST = dict(version="2.2.0", notes="Check this PC and Copy support info in the sidebar.")
TOOL_ANSWERS = {("version", "--output", "json"): (0, '{"azure-cli": "2.79.0"}', ""),
                ("--version",): (0, "gh version 2.63.0 (2024-11-27)\n", ""),
                ("auth", "status", "--hostname", "github.com"):
                    (1, "", "You are not logged into any GitHub hosts. To log in, run: gh auth login\n")}
TOOLS = {"az": "C:\\Program Files\\Microsoft SDKs\\Azure\\CLI2\\wbin\\az.cmd", "gh": "C:\\Program Files\\GitHub CLI\\gh.exe"}
SAMPLE_ERRORS = """2026-11-08T09:12:03  Sentinel Workspace 2.1.0
Traceback (most recent call last):
  File "sentinel_app\\desktop_app.py", line 1281, in dispatch
    data()
  File "sentinel_app\\rules_page.py", line 210, in loaded
    self.render()
KeyError: 'Brute force against Entra ID accounts'
"""


def answer_tool(args, timeout, env=None):
    code, out, err = TOOL_ANSWERS[tuple(args[1:])]
    return subprocess.CompletedProcess(args, code, out, err)


def tuning_shots(app, session, root, shot):
    page, now = app.tuning_page, rule_tuning.now()
    keep, app.session = app.session, session
    page.session = page.tried = session
    page.found = [dict(name=name, workspace=workspace, workspace_id="%08d-1111-4111-8111-111111111111" % n, subscription="", sentinel=n < 4)
                  for n, (name, workspace) in enumerate((("acme-primary", "law-example-sentinel"), ("bluesage-primary", "bluesage-sentinel"),
                                                         ("fabrikam-primary", "fabrikam-law"), ("northwind-primary", "northwind-prod"),
                                                         ("Contoso shared services", "DefaultWorkspace-EUS")))]
    page.selected = {client["workspace_id"] for client in page.found[:4]}
    app.show_page("tuning"); page.set_query(TUNING_QUERY); page.vars["lookback"].set("PT4H"); root.update()
    page.tested = page.inputs()
    for n, (client, every) in enumerate(zip(page.found[:3], (5, 30, 2))):
        runs = [(now - timedelta(hours=back), (back * 7 + n) % 23 if back % every == 0 else 0) for back in reversed(range(168))]
        page.results[client["workspace_id"]] = dict(client=client, runs=runs, status=rule_tuning.DONE)
    lost = page.found[3]
    page.results[lost["workspace_id"]] = dict(client=lost, runs=[], status="Couldn't run: Failed to resolve table 'SigninLogs'")
    page.keep(); page.vars["threshold"].set("8"); page.clients.selection_set(page.found[0]["workspace_id"]); root.update()
    app.status.set("Ready."); app.activity_badge.set("Ready", "success")
    shot(root, "56-rule-tuning")
    app.page_canvases[-1].yview_moveto(1); root.update(); shot(root, "57-rule-tuning-results")
    app.session = keep


def main():
    folder = sys.argv[1] if len(sys.argv) > 1 else "screens"
    temp = tempfile.TemporaryDirectory()
    data = Path(temp.name)
    (data / "clients.json").write_text(json.dumps([
        {"name": "Acme Corporation", "tenant": TENANT}, {"name": "Bluesage Health", "tenant": "bluesage.onmicrosoft.com"},
        {"name": "Fabrikam Defense (GCC High)", "tenant": "fabrikam.onmicrosoft.us"}]))
    (data / "settings.json").write_text(json.dumps({"github_owner": "contoso-soc", "github_repo": "detection-as-code"}))
    (data / "ui-state.json").write_text(json.dumps({"geometry": "1360x900+40+20", "client": "Acme Corporation"}))
    patches = [patch.object(ui, "DATA", data), patch.object(backend, "DATA", data),
               patch.object(ui, "create_handoff", return_value=None),
               patch.object(catalog_page.GitHubReader, "load", fail_github),
               patch.object(rule_builder_page.RuleBuilderPage, "github_probe", staticmethod(lambda: "analyst"))]
    for p in patches: p.start()
    root = tk.Tk()
    app = ui.App(root)
    root.geometry("1360x900+40+20")  # Clamped to the app's minimum size on a scaled display.
    root.attributes("-topmost", True)
    root.update(); settle(root, 600)
    shots = Shots(root, folder); shot = shots.take
    app.rule_builder.github_checking = True  # The builder never probes GitHub during a capture.

    # ---- Connect: signed out, signing in, connected, GCC High and an error
    app.show_page("connect"); shot(root, "01-connect-signed-out")
    app.signin_active = True; app.signin_cancel = threading.Event(); app.signin_handoff = object()
    app.cancel_signin_button.configure(state="normal"); app.signin_button.configure(state="normal")
    app.signin_panel.pack(fill="x", pady=(ui.px(12), 0), after=app.signin_main)
    app.set_busy(True, immediate=True); app.status.set("Waiting for Microsoft sign-in…"); app.render_session()
    app.log("Waiting for Microsoft sign-in…"); app.log("Sign-in window check: msedge.exe — Sign in to your account (sign-in window)")
    shot(root, "02-connect-signing-in")
    app.set_busy(False); app.finish_signin()

    session = Session(); app.session = session
    app.subscriptions = [dict(id=SUB, tenantId=TENANT, name="Acme Production", state="Enabled", isDefault=True),
                         dict(id="99999999-2222-4222-8222-222222222222", tenantId=TENANT, name="Acme Development", state="Enabled")]
    app.subbox.configure(values=[app.subscription_label(r) for r in app.subscriptions]); app.subbox.current(0)
    app.workspaces = [dict(WORKSPACE), dict(WORKSPACE, workspace_name="law-acme-dev", resource_group="rg-acme-dev")]
    app.wsbox.configure(values=[r["workspace_name"] + "  ·  " + r["resource_group"] for r in app.workspaces]); app.wsbox.current(0)
    app.workspace = dict(WORKSPACE)
    app.identity.set("Signed in: analyst@example.com\n" + app.workspace_rows(dict(tenantId=TENANT, id=SUB), app.workspace))
    app.github_pill.set("GitHub: analyst", "success"); app.github_status.set("Signed in to GitHub as analyst.")
    app.log("Signed in. Found 2 subscriptions."); app.log("Loading workspaces…")
    app.log("Found 2 workspaces in this subscription. Selected law-example-sentinel.")
    shot(root, "03-connect-connected")
    session.cloud = GOV_CLOUD; app.sync_connection()
    mfa = ("AADSTS50076: Due to a configuration change made by your administrator, or because you moved to a new "
           "location, you must use multi-factor authentication to access the resource.")
    app.status.set("Couldn't finish: " + advice.first_sentence(advice.friendly(mfa)))
    app.activity_badge.set("Stopped", "danger"); app.show_signin_error(mfa, advice.lookup(mfa))
    shot(root, "04-connect-gcc-high-error")
    app.status.set("Ready."); app.activity_badge.set("Ready", "success"); app.hide_signin_error()

    # ---- Dialogs reached from Connect
    dialog = GovOnboardingDialog(app); shot(dialog.window, "05-dialog-gcc-high-empty")
    dialog.show("READ-ONLY PLAN for fabrikam-workspace-gcch\n\nApp registration:   create  ISI Sentinel Pipeline - Preview\n"
                "App registration:   create  ISI Sentinel Pipeline - Deploy\n"
                "Federated credential: create  repo:contoso-soc@123/detection-as-code@456:environment:sentinel-preview\n"
                "Role assignment:    create  Microsoft Sentinel Reader on rg-example-sentinel\n"
                "Role assignment:    create  Log Analytics Reader on rg-example-sentinel\n"
                "Role assignment:    create  Microsoft Sentinel Contributor on rg-example-sentinel\n"
                "Target file:        create  clients/fabrikam/fabrikam-workspace-gcch.yml\n\nNothing changed.")
    dialog.reviewed = dialog.config(); dialog.controls()
    dialog.say("GCC High onboarding plan ready. Nothing changed. Review the plan, then select Apply reviewed setup.", "success")
    shot(dialog.window, "06-dialog-gcc-high-previewed")
    dialog.failed(dialog.review.get("1.0", "end-1c").replace("\n\nNothing changed.", "") +
                  "\nSTOPPED: Role assignment failed: AuthorizationFailed. The signed-in account can't assign roles on "
                  "rg-example-sentinel.\nAsk the client's administrator for Owner or User Access Administrator, then "
                  "select Preview again.")
    dialog.controls(); shot(dialog.window, "07-dialog-gcc-high-error")
    dialog.window.destroy(); session.cloud = "AzureCloud"; app.sync_connection()

    form = kit.FormDialog(root, "New client", "Clients are saved on this PC only. They never contain credentials.",
                          [("name", "Client name", "", "Shown in the client list."),
                           ("tenant", "Tenant ID or verified domain", "", "Optional. Leave blank to discover after sign-in.")],
                          submit="Add client",
                          validate=lambda v: (_ for _ in ()).throw(kit.FieldError("name", "Enter a client name.")))
    shot(form.window, "08-dialog-new-client"); form.submit(); shot(form.window, "09-dialog-new-client-error"); form.window.destroy()
    app.open_about(); about = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]
    shot(about, "10-dialog-about"); about.destroy()

    # ---- Rules: workspace rules
    app.show_page("rules"); app.rule_view.set("workspace"); root.update()
    page = app.rules_page; page.reset(); shot(root, "11-rules-empty")
    page.summary.set("Loading rules from law-example-sentinel…"); page.empty.show("Loading rules from law-example-sentinel…", busy=True)
    app.set_busy(True, immediate=True); app.status.set("Reading analytics rules…"); shot(root, "12-rules-loading")
    app.set_busy(False)
    page.rows = RULES; page.collection = dict(records=RULES, status="collected")
    page.loaded_session = session; page.loaded_workspace = dict(WORKSPACE)
    page.build_cache(); page.render(); page.label_filters()
    page.summary.set("10 rules from law-example-sentinel"); page.sync(); root.update()
    shot(root, "13-rules-populated")
    first = page.tree.get_children()[0]
    page.tree.selection_set(first); page.tree.focus(first); page.selected(); root.update(); shot(root, "14-rules-detail")
    page.show_notice(advice.friendly("AuthorizationFailed: the client does not have authorization to perform action "
                                     "'Microsoft.SecurityInsights/alertRules/read'", workspace="law-example-sentinel"))
    page.summary.set("Some rules couldn't be read. 10 rules from law-example-sentinel.")
    shot(root, "15-rules-error"); page.banner.pack_forget()
    page.search.set("zzz"); shot(root, "16-rules-no-match"); page.search.set("")

    # ---- Rules: library
    app.rule_view.set("repository"); root.update(); cat = app.catalog_page
    for _ in range(50):
        settle(root, 100)
        if not app.busy: break
    cat.mode.set("GitHub repository"); cat.invalidate(); cat.show_source(False)  # Saved, not read yet: folded.
    app.status.set("Ready."); app.activity_badge.set("Ready", "success"); shot(root, "17-library-empty")
    snapshot = library(); cat.snapshot = snapshot; cat.view.set("Clients"); cat.render()
    cat.loaded(snapshot, "contoso-soc/detection-as-code")
    cat.tree.selection_set("0"); cat.selected(); root.update(); shot(root, "18-library-clients")
    cat.view.set("Rules"); root.update(); cat.tree.selection_set("0"); cat.selected(); root.update(); shot(root, "19-library-rules")
    cat.snapshot = None; cat.render()
    cat.failed("GitHub read failed (HTTP 404): repository not found or no access.")
    shot(root, "20-library-error")
    cat.hide_error(); cat.snapshot = snapshot; cat.render(); cat.loaded(snapshot, "contoso-soc/detection-as-code")
    row = cat.visible[0]
    assign = AssignmentDialog(app, cat.snapshot, row); shot(assign.window, "21-dialog-assign"); assign.window.destroy()
    preview = PreviewDialog(app, cat.snapshot, row); shot(preview.window, "22-dialog-preview"); preview.window.destroy()
    # Find duplicates: the library's duplicate workflow on GitHub, then the report it uploads.
    duplicates = DuplicateDialog(app, cat.snapshot, [row]); shot(duplicates.window, "22b-dialog-duplicates")
    duplicates.reports = dict(duplicate_report(), mode="audit", run_number=42); duplicates.show_results()
    duplicates.say("Run #42 finished. Save reports keeps the CSV and the colour-coded Excel report.", "success")
    shot(duplicates.window, "22c-dialog-duplicates-results"); duplicates.close()
    history = WorkflowHistoryDialog(app); settle(root, 800); shot(history.window, "23-dialog-history"); history.window.destroy()

    # ---- Rules: drift between the library's acme target and the workspace rules read above
    app.rule_view.set("drift"); root.update(); drift = app.drift_page
    different = next(iid for iid in drift.tree.get_children() if drift.entries[int(iid)]["kind"] == "different")
    drift.tree.selection_set(different); drift.tree.focus(different); drift.selected(); root.update()
    shot(root, "39-rules-drift")
    # A library rule live here but not assigned to acme: Assign to this client…, and the dialog it opens.
    unassigned = next((iid for iid in drift.tree.get_children()
                       if drift.entries[int(iid)]["kind"] == "live_only" and drift.entries[int(iid)]["rule"]), None)
    if unassigned is not None:
        drift.tree.selection_set(unassigned); drift.tree.focus(unassigned); drift.selected(); root.update()
        shot(root, "39b-rules-drift-assign")
        opened = []
        with patch("sentinel_app.drift_page.AssignmentDialog",
                   side_effect=lambda *args, **kwargs: opened.append(AssignmentDialog(*args, **kwargs))):
            drift.action_button.invoke()  # As the button opens it: this client ticked, at the rule's live state.
        shot(opened[0].window, "39c-drift-assign-dialog"); opened[0].window.destroy()
    # Several rules selected: Assign N rules to this client…, and the one dialog for all of them.
    several = [iid for iid in drift.tree.get_children()
               if drift.entries[int(iid)]["kind"] == "live_only" and drift.entries[int(iid)]["rule"]]
    if len(several) < 2:  # The sample library assigns few rules elsewhere: add a rule that isn't.
        several = [iid for iid in drift.tree.get_children() if drift.entries[int(iid)]["kind"] == "live_only"][:3]
    drift.tree.selection_set(several); drift.selected(); root.update()
    shot(root, "39d-rules-drift-assign-several")
    opened = []
    with patch("sentinel_app.drift_page.AssignmentDialog",
               side_effect=lambda *args, **kwargs: opened.append(AssignmentDialog(*args, **kwargs))):
        drift.action_button.invoke()
    if opened: shot(opened[0].window, "39e-drift-assign-several-dialog"); opened[0].window.destroy()
    # Not in library, made in the portal: Add to library…, and the Rule builder it opens.
    portal = next(iid for iid in drift.tree.get_children()
                  if drift.entries[int(iid)]["live"] and drift.entries[int(iid)]["live"]["name"] == RULES[-1]["name"])
    drift.tree.selection_set(portal); drift.selected(); root.update()
    shot(root, "39f-rules-drift-add-to-library")
    key = drift.show_key(); settle(root)
    shot(key.window, "39h-drift-key"); key.window.destroy()
    with patch("sentinel_app.drift_page.read_rule", return_value=RULES[-1]):  # As read at the pipeline's API version.
        drift.action_button.invoke(); settle(root, 1200)
    shot(root, "39g-builder-from-the-workspace")
    app.show_page("rules"); app.rule_view.set("drift"); root.update()

    # ---- Rule builder
    app.show_page("builder"); root.update(); builder = app.rule_builder
    builder.github_checked("analyst", None)
    shot(root, "24-builder-new")
    builder.load_form(valid_form()); builder.vars["name"].set("Brute force against Entra ID accounts")
    shot(root, "25-builder-basics-filled")
    builder.steps.select(1); root.update(); shot(root, "26-builder-query")
    # Run test query, answered here with sample rows and a sample syntax error (no Azure call).
    query = builder.texts["query"].get("1.0", "end-1c")
    builder.test_passed(dict(columns=TEST_COLUMNS, rows=test_rows(), more=False, partial=None, elapsed=1.84,
                             seconds=query_runner.test_window("Scheduled", builder.vars["queryPeriod"].get()),
                             workspace_name=WORKSPACE["workspace_name"]), session, query)
    root.update(); shot(root, "45-builder-test-query")
    builder.test_failed(query_runner.failure(TEST_SYNTAX_ERROR), dict(WORKSPACE), query, session)
    root.update(); shot(root, "46-builder-test-query-error")
    builder.clear_test(); app.root.update(); app.page_canvases[ui.PAGES.index("builder")].yview_moveto(0)
    # The KQL check under the query box, with a misspelt table and step.
    kit.set_text(builder.texts["query"], 'SignLogs\n| wher ResultType != "0"\n| summarize Attempts = count() by UserPrincipalName')
    builder.check_kql(); root.update(); shot(root, "47-builder-kql-check")
    # The completion list while a column is typed, and the Query box in another theme.
    box = builder.texts["query"]
    kit.set_text(box, 'SigninLogs\n| where ResultType != "0"\n| where Us'); builder.check_kql()
    box.focus_force(); root.update()  # The list closes when the box loses the keyboard: let the focus settle first.
    box.mark_set("insert", "end-1c"); builder.editor.suggest(); root.update()
    shot(root, "48-builder-kql-complete"); builder.editor.hide()
    builder.set_kql_theme("Midnight"); kit.set_text(box, query); builder.check_kql(); root.update()
    shot(root, "49-builder-kql-midnight"); builder.set_kql_theme("Daylight")
    kit.set_text(builder.texts["query"], query); builder.check_kql(); builder.clear_test()
    app.status.set("Ready."); app.activity_badge.set("Ready", "success")  # Not the test's flash.
    builder.steps.select(2); root.update(); shot(root, "27-builder-mitre")
    # The technique picker: a ticked parent opens with its sub-techniques tinted, and the search narrows the list.
    picker = builder.picker
    app.scroll_into_view(picker.frame); root.update(); shot(root, "27b-builder-techniques")
    picker.search.set("firewall"); picker.render(); root.update(); shot(root, "27c-builder-technique-search")
    picker.search.set(""); picker.render(); app.scroll_into_view(builder.pages[2]); root.update()
    builder.vars["name"].set(""); builder.validate(); root.update(); shot(root, "28-builder-error")
    builder.vars["name"].set("Brute force against Entra ID accounts"); builder.validate(); root.update()
    shot(root, "29-builder-review-checked")
    builder.github_checked(None, "GitHub read failed. Run gh auth login")  # Not signed in: the toolbar says so.
    shot(root, "30-builder-github-bar"); builder.github_checked("analyst", None)
    review = ReviewDialog(builder); shot(review.window, "31-dialog-submit"); review.window.destroy()
    submissions = ReviewHistoryDialog(builder); settle(root, 800); shot(submissions.window, "32-dialog-my-submissions")
    submissions.window.destroy()

    # ---- Query clients: every Azure answer is a sample
    capture_query(app, shot, data)
    capture_hunt(app, shot, data)

    # ---- Rule tuning: sample counts for three clients (no Azure call), compared with an earlier run
    tuning_shots(app, session, root, shot)

    # ---- Help, a failed task, and the offer to restore unsaved builder work
    help_window = app.open_help(); shot(help_window, "36-dialog-help"); help_window.destroy()
    raw = "AuthorizationFailed: the client does not have authorization to perform action 'Microsoft.SecurityInsights/alertRules/read'"
    alert = kit.MessageDialog(root, "Couldn't read analytics rules", advice.friendly(raw, workspace="law-example-sentinel"),
                              details=raw, tone="danger")
    shot(alert.window, "37-dialog-task-error"); alert.window.destroy()
    restore = kit.MessageDialog(root, "Restore unsaved rule?", "Sentinel Workspace closed before your changes to "
                                "“Brute force against Entra ID accounts” were saved. Restore the copy kept on "
                                "02 Nov 2026 at 14:20?", tone="info", icon="help", ok="Restore", cancel="Discard")
    shot(restore.window, "38-dialog-restore"); restore.window.destroy()

    # ---- Support tools: the update notice on Connect, Check this PC and Copy support info
    with patch.object(support, "_run", answer_tool), patch.object(support.shutil, "which", TOOLS.get), \
         patch.object(support, "read_latest", lambda folder: dict(LATEST)), tempfile.TemporaryDirectory() as logs:
        app.settings["update_folder"] = SHARE
        app.show_page("connect"); app.update_checked(SHARE, dict(LATEST), None); settle(root)
        shot(root, "41-connect-update-notice")
        with patch.object(threading.Thread, "start", lambda thread: None):  # Caught while it checks.
            check = app.open_check_pc()
        shot(check.window, "42-dialog-check-pc-checking")
        support.run_checks(data, SHARE, report=check.show); check.finished()
        shot(check.window, "43-dialog-check-pc-results")
        logged, app.error_log = app.error_log, Path(logs) / "errors.log"
        app.error_log.write_text(SAMPLE_ERRORS, encoding="utf-8")
        info = app.support_info_dialog(app.support_info([check.checks[key] for key, _ in support.CHECKS]), check.window)
        shot(info.window, "44-dialog-support-info"); info.window.destroy(); check.window.destroy()
        app.error_log = logged
        del app.settings["update_folder"]; app.check_for_update()

    # ---- A large window (the shots above are at the smallest size the app allows)
    app.toggle_ids(True)  # The workspace IDs, opened.
    root.geometry("1700x1100+20+10"); app.show_page("connect"); settle(root, 500); shot(root, "33-connect-wide")
    app.show_page("rules"); app.rule_view.set("workspace"); settle(root, 500); shot(root, "34-rules-wide")
    app.rule_view.set("drift"); settle(root, 500); shot(root, "40-rules-drift-wide")
    app.show_page("builder"); settle(root, 500); shot(root, "35-builder-wide")
    # A very wide window: the builder takes the width, and test results get the room.
    root.geometry("2200x1250+0+0"); builder.steps.select(1); settle(root, 500)
    builder.test_passed(dict(columns=TEST_COLUMNS, rows=test_rows(), more=False, partial=None, elapsed=1.84,
                             seconds=query_runner.test_window("Scheduled", builder.vars["queryPeriod"].get()),
                             workspace_name=WORKSPACE["workspace_name"]), session, query)
    settle(root, 500); shot(root, "48-builder-test-query-extra-wide")
    root.geometry("1700x1100+20+10"); settle(root, 500); capture_query(app, shot, data, wide=True)

    for timer in root.tk.call("after", "info"):
        root.tk.call("after", "cancel", timer)
    root.destroy()
    # A failing Tk callback only shows as 'Something went wrong' in a shot; print it here too.
    log = data / "logs" / "errors.log"
    errors = log.read_text(encoding="utf-8") if log.exists() else ""
    for p in patches: p.stop()
    temp.cleanup()
    print("Saved to", shots.folder.resolve())
    if errors:
        print("Unexpected errors during the capture:", errors, sep=chr(10), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
