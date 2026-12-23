# Sentinel Workspace — desktop guide

Open **Sentinel Workspace.exe** (from a copy of the repository, Start-Sentinel.cmd). Azure CLI
2.76+ must be installed on the PC. GitHub CLI is needed only for the rule library and for
submitting rules for approval.

The app has seven sections in the sidebar: **Connect**, **Onboarding**, **Rules**, **Rule builder**,
**Audit**, **Query clients** and **Rule tuning** (Ctrl+1 to Ctrl+7). The status bar shows the app version,
**About Sentinel Workspace** at the foot of the sidebar shows the version, the Python and Tk
builds (Tk with its patch level, such as 8.6.15) and the app data folder, and a welcome banner
on Connect points a new analyst at the two things to set up until a client or a rule library
exists. **Help & prerequisites** (or F1) opens this guide inside the app, in the packaged exe
too; **Open license** in About shows the license the same way. If something isn't working,
start with **Check this PC**, also at the foot of the sidebar, and send **Copy support info**
to whoever supports you (see Check this PC and support info, below).

Only one copy of the app runs at a time: starting it again brings the open window forward. If
the open copy was started with **Run as administrator**, the app says so instead; switch to it
from the taskbar.

## Connect

1. Choose a saved **Client**, or select **New client** to add one with a name and an
   optional tenant ID or domain. With the list focused, type the first letters of a client's
   name to jump to it. The **⋯** menu saves an edited tenant to the client or removes the
   client (only the local entry, after a red **Remove** confirmation). Switching clients
   clears the selection without asking; Session activity notes the switch. Switching back
   to the client you signed in for lists its subscriptions again and returns to its last
   workspace, without another sign-in.
2. The tenant line shows the client's saved tenant; select **Change** to edit it. Leave it
   blank to discover every directory your account can access. Choose **Browser** or
   **Windows account** as the sign-in method.
3. Select **Sign in to <client>** (**Sign in with Microsoft** when no client is chosen), or
   press Enter in the tenant field, and complete sign-in and MFA. While Microsoft is
   waiting, a panel says where to finish (your browser, or the Windows account window for
   **Windows account**) and offers **Bring window forward** and **Cancel sign-in**. If
   sign-in fails, a red banner under the button explains why in plain words; **Copy
   details** copies Microsoft's full message.
4. Select the subscription and Log Analytics workspace. Each subscription shows its name, its
   state when it isn't Enabled, and a shortened ID. Workspaces refresh when the
   subscription changes. After sign-in the app picks the subscription and workspace you
   used last for that client (remembered on this PC), or else the default subscription and
   its first workspace. **Copy details** and **View analytics rules** (the one blue button
   once you are connected) sit right under the lists. **+ Show workspace IDs** opens the tenant, subscription, resource group,
   workspace name and workspace ID (the app remembers whether it is open); right-click an
   ID to copy just that one, or use **Copy details** for all of them. **Refresh** beside
   each list asks Azure again (for example after access was just granted), and **Can't see
   a subscription?** runs a read-only check for a subscription ID copied from the portal.

**Activate Contributor**, under the workspace's buttons once a workspace is selected, gives your own account the
**Contributor** role on the selected subscription, which onboarding needs beside **User Access Administrator**.
It checks your roles first: if you already have Owner or Contributor it says so and adds nothing; if you can't
assign roles there, it says which roles you have. Then it asks before assigning, using your User Access
Administrator role. The assignment doesn't expire, so Connect shows it (with when it was added) and the button
becomes **Remove Contributor**. Signing out asks whether to remove it first (**Remove and sign out**), and switching
to another client reminds you that it's still active. The assignments the app added are listed in
`desktop-data/access/contributor.json` until removed. Azure applies a new role to a fresh sign-in: sign in to the
client again (**Sign in again** on Onboarding does it in one step) before you check or onboard.

**Open CyberQP** at the foot of the Sign in card opens the CyberQP portal. Activate JIT
access through your organization's normal process before connecting; opening CyberQP does
not sign the app in. The app uses Azure CLI and never collects your password. **Sign out**
is in the account panel at the bottom of the sidebar.

**Rule library** stores the `organization/repository` of your team's private detection
repository. The Rules page's library view and **Submit for approval** use it. Select
**Save** to keep it, and **Sign in to GitHub** if the card says you are not signed in; the
one-time device code appears in **Session activity**.

## Rules

The switch at the top chooses **Workspace rules**, **Rule library** or **Drift**; the
choice is remembered between sessions.

**Workspace rules** reads every configured analytics rule in the selected workspace,
including disabled rules, and summarises totals by state. The dot beside each rule shows its
state: blue for enabled, grey for disabled, amber for not specified. Severity is coloured in
its own column: High red, Medium amber, Low green, Informational slate. Search by name, rule ID,
severity or type (Ctrl+F), filter by state, and select a row to see its description,
schedule, MITRE mapping, query and raw configuration. **Refresh** (F5) reads Azure again;
**Export all…** writes a ZIP with raw JSON, CSV and collection details for every loaded
rule. Missing enabled flags are shown as Not specified; incomplete or denied reads are
labelled, with a plain explanation when the reason is known (for example, which role your
account needs). This view does not list generated alerts or modify rules. Azure public
cloud only. Right-click a value in the details, such as the rule ID, to copy it.

**Rule library** reads clients, rules and assignments from the GitHub repository set on
Connect (**GitHub**) or from a **Folder on this PC**. It needs no Azure sign-in.
**Refresh library** (F5) reads it again; if it can't be read, a red banner in the source
card says why and how to fix it. Select a rule and choose **Edit selected rule**,
or double-click it, to open it in the Rule builder. **Assign to clients…** and **Preview
and deploy…** sit above the list and in the right-click menu of a rule. Ctrl-click or
Shift-click selects several rules: **Assign N rules to clients…** then assigns them all in
one request (up to 50), at the rule state you choose; editing and previews take one rule at
a time. **Library issues**, **Find duplicate rules…**, **Open saved assignment…** and
**Preview & deployment history…** are in the **Library ▾** menu on the Rule library card.
In the client lists of those dialogs, Space ticks or clears a client. The history lists
request and check times in your local time; point at a time to see it in UTC, as the
receipts store it.

**Find duplicates…** (after **Preview and deploy…** when the row has room; always in the
**Library ▾** menu as **Find duplicate rules…**) runs the library's duplicate workflow
(`.github/workflows/sentinel-rule-duplicates.yml`) on GitHub across the clients you tick (every
enabled client to start with). The workflow signs in with the pipeline's identity, so it reads
each client's workspace without you signing in to it, and its results match a run started
from GitHub. Choose what to run. **From the scan** works on each workspace as it is, with no
library rules to choose:

| Run | What it does |
|---|---|
| **Scan workspaces** | Read-only. Groups the rules in each workspace that look like copies of each other (same name, same template or a similar query), whether or not the library manages them. |
| **Preview cleanup** | Read-only dry run of Clean up duplicates: for every group of two or more enabled look-alike rules, the one rule it would keep and the others it would disable. |
| **Clean up duplicates** | Keeps one rule enabled in each such group and disables (never deletes) the rest. The rule kept is the library rule when the group has one (so the pipeline never turns a disabled copy back on), otherwise the most recently modified. A group with two enabled library rules is skipped: change it in the library. With **Only disable exact copies** (ticked to start with), a rule is disabled only when its query is identical to the rule kept (comments, spacing and case aside); the others are listed as **Review** and left enabled. It asks you first, and GitHub asks for approval of the production environment before the run changes anything. |

**From library rules** works from the library rules you choose:

| Run | What it does |
|---|---|
| **Audit library rules** | Read-only. Lists workspace rules that copy the library rules you choose (or, with none chosen, the rules assigned to each client), and what Disable library copies would do with each. |
| **Preview disabling** | Read-only dry run of Disable library copies for the rules you choose. |
| **Disable library copies** | Disables (never deletes) those copies, keeping the library rule. It asks you first, and GitHub asks for approval of the production environment. |

**Retired from the library** works from the library's retired list, `rules/retired.yml`: the
rules deleted from the library, by ID. The pipeline deploys each rule under its library ID and
never deletes one, so a deleted rule keeps running wherever it was deployed until these runs
remove it. There is nothing to choose but the clients; the run reads the list on `main`:

| Run | What it does |
|---|---|
| **Preview removal** | Read-only. Lists the rules in each workspace whose ID is on the retired list. |
| **Delete retired rules** | Deletes those rules from each workspace, and only those exact rule IDs: portal, Content hub and built-in rules are never touched. It asks you first, and GitHub asks for approval of the production environment. A deleted rule can't be turned back on in the portal; putting one back means restoring its file from git history, taking it off the retired list and deploying it. |

When you delete a rule file, list it in `rules/retired.yml` in the same pull request (its `id`,
`name`, former `path`, the `retired` date as a quoted `YYYY-MM-DD`, and a `reason`); the
library's check fails on an ID a library rule still uses. Retire runs save the CSV and Excel
reports only, without a Word report. They need the library's duplicate workflow from December
2026 or later on `main`; with an older one, Check says to merge the update.

The cleanup modes need the library's duplicate workflow from November 2026 or later on `main`;
with an older one, Check says to merge the update. The rules selected in the Rule library when you open it are the ones checked; beside **Rules**,
**All library rules** checks every one and **Choose rules…** lets you tick them (search by name
or file). **Query similarity** (90% to start with) sets how alike two queries must be to count as copies;
**Other names** adds older display names to treat as copies, separated by semicolons. Select
**Check**: the app reads the library and the workflow on GitHub and shows exactly what the run
will do, then **Start run** starts it. The dialog follows the run every 15 seconds (it says
when the run is waiting for approval) and, once it finishes, downloads its reports and lists
them with the report's colours: amber for a copy that would be disabled, green for one this run
disabled, red for a failure (or, in a scan, a group with more than one enabled rule), blue for
a similar-query match to review, grey for skipped or already disabled. **Save reports…**
saves the run's CSV and its colour-coded Excel report (summary sheet, colour key and per-client
counts), and a Word report the app makes from the same rows, to the folder you choose, named
after the run (for example `rule-duplicates-run42.docx`), and never over an existing file; **Open
Word report** then opens it. The Word report is for the people who act on the findings: the run's
details (what ran, for which clients, at which library revision, and a link to the run), a summary
with the counts, results by client, recommended next steps, every finding by client in the same
colours as the Excel report, and how duplicates are found. It carries your organization's logo
when `desktop-data/branding` has one, and is marked Confidential in its header. **New check** brings the choices
back. Each run started is saved on this PC, so **Show last run** reopens it after you close the
dialog. GitHub keeps the reports for 14 days.

**Drift** compares the two for the connected client, using only what the other two views
have read: it starts no Azure or GitHub read of its own. It finds the client target in the
library that deploys to the selected workspace — by workspace ID, or else by subscription,
resource group and workspace name, or else by tenant and workspace name (a tenant alone
never matches, because Lighthouse targets record the managing tenant) — and matches rules
by rule ID. It lists three kinds of drift: **Missing** (assigned to the target but not in
the workspace), **Different** (the workspace's enabled state or severity differs from the
library's, after the target's overrides) and **Only in workspace** (live rules that are not
in the library, or are in it but not assigned to this target). Other settings, such as the
schedule, don't count as drift. Search and filter as in the other views, and select a rule to
see the library's and the workspace's settings side by side (differences in red), its rule
ID, file, target and overrides, and both full configurations. A banner warns when the target
is switched off in the library, when not every workspace rule could be read, or when an
assigned rule file is missing from the library; the list says so when no target, or more
than one, deploys to the workspace. **Refresh** (F5) reads the workspace rules again and
**Refresh library** reads the library again. Opening Drift reads the saved GitHub library
once if none is loaded, as Rule library does. Right-click a rule to copy its name or ID, or
to open it in Workspace rules or Rule library. **Key** in the card's header explains each
wording in the Drift column (Missing from workspace, State or Severity differs, Not assigned
here, Retired from library, Not in library) with its dot and the filter it's under: what it means, what usually
causes it and the button that fixes it; pointing at a filter says the same in short.

The details of a drifted rule offer the step that brings it in step, also in its right-click
menu. **Assign to this client…** (a library rule not assigned to this target) opens the Rule
library's assignment dialog with this client ticked and the rule state set to the one live in
the workspace. **Preview and deploy…** (a Missing or Different rule) opens the preview dialog
with this client ticked. Select several rules (Ctrl-click or Shift-click) to assign every
selected rule that isn't assigned here in one request, as **Assign N rules to this client…**;
the rule state starts as **As in the workspace**, each rule at its live state, when they
differ. Both go through review exactly as they do from Rule library, and
need the library from your team's GitHub repository.

A rule whose ID is on the library's retired list (`rules/retired.yml`) shows as **Retired from
library**, with the date and reason it was retired, and offers **Delete retired rules…**: the
duplicate dialog on **Preview removal**, with this client ticked. Its runs cover every rule on
the retired list, not only the one selected. **All clients…** counts each client's retired rules
in a **Retired** column of their own, apart from **Not in library**.

A rule that is **Not in library** offers **Add to library…** when the library can hold it (a
Scheduled or NRT rule whose ID is a GUID). The app reads that one rule from Sentinel again,
at the API version the library's pipeline deploys with (newer versions leave sub-techniques
out), converts it to the library's format, and checks that the converted rule would deploy
back exactly as it is live. Only then does it open the rule in the Rule builder as a new rule
with the same rule ID, with a note naming anything the conversion had to tidy and anything the
library's checks will ask for (a description of at least 20 characters, MITRE details). Check
it, then **Submit for approval** as for any new rule; once merged, Drift shows it as Not
assigned here, ready to assign. If the rule wouldn't deploy back exactly, the app says which
settings differ and opens nothing. Fusion, Microsoft incident-creation and other built-in rule
types have no query of their own, so they stay in the portal and offer no step.

## Rule builder

Start with **New rule** (Ctrl+N), **Edit existing rule…** (opens the rule library, loaded
and ready to pick from) or **Open…**, which lists your recent drafts and can open a rule
file or a draft file from disk. When a rule file's ID matches a rule in the library, the
file is linked to that rule and submitted as an update.

Work through the five steps — Basics, Query & schedule, MITRE ATT&CK, Advanced and
Review. Run every and Look back are entered as a number and a unit. On MITRE ATT&CK, tick
the tactics, then tick techniques in the list under them instead of typing IDs: it holds
every ATT&CK Enterprise and ICS technique at the version Sentinel is aligned to (13.1), each
parent with its sub-techniques under it; ICS ones are marked (ICS), as some names are in both
(Masquerading is T1036 and, for ICS, T0849). Ticking a parent opens it and tints its
sub-techniques; ticking a sub-technique ticks its parent too, as Sentinel needs. Search by ID
or name ("ics" lists the ICS ones), and **Only the tactics ticked above** narrows the list.
An ID the list doesn't hold, such as a retired one (T1086 PowerShell, now T1059.001), is kept
and named under the list, with **Remove** and, for retired IDs, **Use the new IDs**; type a
whole ID the list lacks into the search and **Add** keeps it as typed. An ID in the wrong field,
or a sub-technique whose parent isn't ticked (from an older draft or file), is named there
too, and **Fix these** puts it right. To move the list to a
newer ATT&CK version when Sentinel does, run `py scripts\update_attack_catalog.py` with its
`SENTINEL_VERSION` changed. The pill beside the
title shows whether the draft is new, saved, has unsaved changes, has been checked or has
been submitted. **Save draft** (Ctrl+S) keeps the draft under its rule name in
`desktop-data/drafts` without asking for a file name. **Check rule** checks the repository
schema and shows the file; **Export rule file…** saves it. **Submit for approval** checks
the rule against the library, shows exactly what will change (added lines green, removed
lines red) and the clients that use the rule, asks why the rule is changing, then opens a
pull request that is ready for a teammate's review; your note becomes its description.
The library and file path sit under **Where it will be saved**; a new rule starts in the
folder of its first MITRE tactic (CommandAndControl goes to `command-and-control/`), or in
`uncategorized/` without one, as the library files its rules. New rules start disabled.
Closing the app asks before discarding an unsaved draft. Every 30 seconds the builder also
keeps a recovery copy of unsaved work (`desktop-data/drafts/.autosave.rule-recovery.json`),
and again when Windows signs out or restarts with the app open. If the app or the PC stops
before you save, the next start offers to restore it: **Restore** opens it as unsaved work,
**Discard** deletes it, and Esc (or closing the question) keeps it for the next start unless
you start new work first. Saving the draft or closing the app normally removes the copy.

The query is checked on this PC as you type, and the line under the Query box says what it
found, with the line and column; each problem is also underlined in the query. Red marks
what KQL always rejects (a quote or bracket left open, a `|` with nothing before or after
it); **Check rule** and **Run test query** stop on these. Amber marks likely slips that
don't stop anything: a step KQL doesn't have (`| wher`, with the one you probably meant),
a step in capitals, `=` instead of `==` in `where`, `&&` or `||` instead of `and` / `or`,
a table name a letter or two off a common one (`SignLogs`: did you mean `SigninLogs`?), and
a built-in function or `where` operator a letter or two off or in capitals (`tostrng(`,
`contians`, `AND`). Custom tables, your own functions and watchlists are never flagged. Microsoft's
own KQL parser, the one behind Azure's query editors, checks the query too: it finds anything KQL
can't read, such as a missing comma or a missing `by`, and turns a likely slip red when it really
breaks the query. It runs on this PC and sends nothing. It doesn't know a client's tables, columns
or saved functions; Run test query, below, is the real test for those.

When the check knows the spelling it suggests, a link beside the line puts it in: **Change to
where** for one slip, **Fix all 3** for several. You can also right-click an underlined word
and choose **Change to…**, or press **Ctrl+.** with the caret on it. **Ctrl+Z** undoes it.

The Query box colours each part of the query as you type: steps, tables, functions, operators,
text in quotes, numbers and comments. **Theme**, at the right under the box, switches between
Daylight, Midnight and Neon; the app remembers your choice on this PC.

While you type, a list offers what fits at the caret: steps after a `|`, tables where a query
starts or joins, and elsewhere the common columns of the tables the query reads, names the
query already uses, functions and operators. Typing a name's initials finds it too (`upn` for
`UserPrincipalName`). **Up** and **Down** choose, **Tab** inserts and **Esc** closes the list;
**Ctrl+Space** opens it anywhere. **Enter** inserts only after you chose with the arrows, or
to finish a step you are typing after a `|`; otherwise it starts a new line as usual. The
columns are the usual ones for well-known tables, not your workspace's own schema, so a
custom column appears in the list once you have typed it in the query.

**Run test query**, under the schedule on Query & schedule, runs the draft's query read-only
against the workspace chosen on Connect and shows how many rows came back, how long it took
and the first 50 rows (point at a shortened value to see it in full; Ctrl+C copies the
selected rows). It covers the rule's Look back, at most the last day (near real-time rules,
which have no Look back, use the last day), and the line beside the button says which
period it will use. A query Log Analytics can't run, a missing permission (Log Analytics
Reader or Microsoft Sentinel Reader on the workspace's resource group) or a query that takes
longer than 2 minutes is explained in plain words under the button, with Log Analytics' own
reason and **Copy details**; when Log Analytics can't find a table that is a letter or two
off a common one, it also names the one you probably meant. Changing the query or Look back marks the results **Out of
date** until you run the test again; a new rule, or signing out, removes them. The button is
greyed, with the reason beside it, until you are signed in with a workspace chosen, and for
Azure Government (GCC High) workspaces. Results are only shown, never saved, and nothing in
the workspace changes. The query is still tested again by the pipeline after approval.

When a check fails, the builder opens the step with the problem, outlines the field in red
and explains the fix under it. On opening the Rule builder, the app checks GitHub sign-in: a
pill in the toolbar shows **GitHub: <account>** (the Rule library card on Connect says the
same), **GitHub: not signed in** with a **Sign in to GitHub** action, or **Rule library not
set** with **Go to Connect** when no library is set. The form stays editable while the app
reads something in the
background. **My submissions…** lists what you submitted from this
PC and asks GitHub for each one's current state (GET requests only): waiting for review,
changes requested, approved, merged or closed. **View changes** reopens one and **Open in
GitHub** opens its pull request.

## Audit

**Audit** runs read-only checks of one client's workspace. Sign in on **Connect**, choose a
**Client** and an **Audit**, then select **Run audit** (F5). The list has the rule library's enabled clients
and every other client your sign-in reaches through Lighthouse, so it works without a rule library too. You
don't connect to the client first, and nothing in the workspace changes. More audits will join the **Audit** list.

**Log sources** lists every table that received data in the last 7 days, largest first, with
when data last arrived (to the hour, from the workspace's Usage table) and how many MB came in.
The line above the list counts the Windows and Linux machines online on the Azure Monitor Agent
in the last hour, and how many of the Windows ones sent no Windows Security Events in 2 days:
the machines **Silent Security Events - Agent Online** would alert on. **Connector** names the data connectors that bring a table.

**Connectors**, beside **Tables**, lists every data connector installed or set up in the workspace:

| Status | Meaning |
| --- | --- |
| **Receiving data** | At least one of its data types arrived in the last 7 days. **No data in 7 days** names those that didn't. |
| **No data** | It is installed, but nothing it brings arrived in 7 days: it may never have been connected, or have stopped. |
| **Not sure** | Its data couldn't be checked, or it doesn't say what it brings. |
| **Set up** | It is connected, but Sentinel keeps no way to check its data. Look for its table under **Tables**. |

Logs sent straight to the workspace, without a connector, show under **Tables** with no connector. Search either
list (Ctrl+F), sort it by any column, and **Save CSV…** saves the one on show. Choosing another client or
audit clears both until you run it for that one.

## Query clients

**Query clients** lists every client's alerts, and runs a hunt or your own KQL query on every client at
once or only on the clients you tick. It only reads: nothing in any tenant changes. **Alerts**, **One
query** and **Hunt** at the top switch between the three; the ticked clients stay the same.

### Alerts: from an alert to a hunt

The page opens on the alerts of the last 24 hours, one line for each alert title, those at the most clients
first. It reads them once after you sign in; **Refresh** (F5) reads them again.

1. Select an alert. The clients that have it are ticked and move to the top of the client list.
2. Check **Hunt** under the list. The app offers the one made for that kind of alert, such as **Privileged
   role and sign-in method changes**; choose another if you like. The line below says which accounts,
   addresses, domains or file hashes the hunt gets from the alert.
3. Select **Run hunt on … clients**. The results open under **Hunt**; **Alerts** brings the list back.

Right-click an alert to run any hunt at once, or choose **Edit rule** to open the rule that raised it in the **Rule
builder**. A rule in the rule library opens as an edit of its file. One only the client has is read from there and opens
as a new library rule; when clients have a copy each, tick only the client whose copy you want. Nothing changes at any
client until the rule is approved and deployed. **Edit rule** is off for alerts from Defender and other products, which
no Sentinel rule raised.

**Several clients** and **High** narrow the list, and the
headings sort it. The list shows what was raised, not what is still open: closing an incident doesn't
remove its alerts. An account named without a full sign-in name (user@company.com) can't be searched for,
so it is left out, and the page says so.

Beside a client, **No alerts** means a quiet time range. **Sends no alerts** means none arrived in the last
30 days, so check that its data connectors and rules are working.

### One query

1. Sign in on **Connect** with the account that reaches the clients, and load the rule library, which
   names them. You don't connect to each client first.
2. Write the query. The box colours, checks and completes KQL as the Rule builder's does.
3. Choose a **Time range** (up to 90 days) and **Rows per client** (up to 5,000). A time filter in the
   query narrows the range further but can't reach past it.
4. Tick the clients. Every client starts ticked except those the library has switched off; the box in
   the heading ticks or clears all of them, and right-clicking one offers **Tick only this client**.
5. Select **Run on … clients** (F5, or Shift+Enter in the query). Five clients are queried at a time.
   The **Status** column follows each one, and **Cancel** stops the rest and keeps the rows already in.

**Which clients one sign-in reaches.** The managing tenant's account reaches every client delegated to
it through Azure Lighthouse. The page looks up every delegated Microsoft Sentinel workspace once you are
signed in, so a client the rule library doesn't have yet is listed too, as **Not in library**, and
ticked. It goes by its Azure subscription's name; where several share one, such as "Azure subscription 1",
the workspace's name comes first, with the start of its workspace ID if that is shared too. **Show details**
has the full ID, and adding the client to the library gives it a proper name. A **GCC High** client is in Azure Government, which that sign-in can't reach, so it can't be
ticked: run the query in that client's own portal (portal.azure.us). Signed in to a single client's
tenant, only that client answers and the others say **No access**.

Each row starts with its client. One client failing never stops the others. A banner says which clients
gave no results, weren't queried, or were cut off at the row limit. The Status column has every client's
outcome; select a client and choose **Show details** for what to do and Azure's full message. The common
ones are **No access** (check the Lighthouse delegation), **Table or column missing** (that workspace
doesn't collect the table), **Timed out** and **Sign in needed**.

Sort the rows by any heading and copy selected ones with Ctrl+C. A very large answer is shown in part,
with a share for every client, and the line above the list says so. **Save CSV…** saves every row, with
the client, workspace and status beside it and one line for each client without rows. Text that a
spreadsheet could run as a formula is escaped with a leading apostrophe. Signing out
clears the results, and neither they nor the query are kept when the app closes.

**Tick clients with rows** ticks only the clients that returned something, so the next query or hunt
goes to all of them together.

### Hunt: the same alert at many clients

A hunt is a saved set of queries that run together. When several clients raise the same alert:

1. Select **Hunt** and choose **Same alert across clients**. Type the alert's name, or part of
   it, and select **Run hunt on … clients** (F5, or Enter in the box).
2. The grid shows every client against every query, the clients with hits first. Select a number to read
   its rows, or a query's name to read every client's rows in one list. The accounts, addresses, devices
   and files the alerts name are there too: one that appears at several clients points to a common cause.
3. Select **Tick clients with hits** (**Tick hits** in a narrow window). Only those clients stay ticked.
4. Choose the next hunt, or switch to **One query** and write your own. It runs on all of them at once.

The other hunts are **Compromised account**, **Privileged role and sign-in method changes**, **New user
assigned to privileged role**, **Malicious URL click**, **Authentication methods changed for privileged account**,
**Password spray**, **Unfamiliar sign-in properties**, **IP, domain and file hash sweep** and **Suspicious inbox rules**.
Playbooks say how to judge the results and what to do next, for
[a new admin role](https://github.com/aring87/sentinel-workspace/blob/main/docs/PLAYBOOK-PRIVILEGED-ROLE.md),
[a malicious URL click](https://github.com/aring87/sentinel-workspace/blob/main/docs/PLAYBOOK-MALICIOUS-URL-CLICK.md), and
[sign-in methods, password sprays and unfamiliar sign-ins](https://github.com/aring87/sentinel-workspace/blob/main/docs/PLAYBOOK-SIGN-IN-ALERTS.md).
Paste lists of addresses, domains or hashes as they are, including 1.2.3[.]4 and hxxps://.
**View queries** shows what a hunt runs.

**What a square says.** A red number is how many rows were found (**+** means there are more). **0** means
nothing was found and the client does send the logs. **No data** means the client sent nothing to those
tables in the time range (for alerts and incidents, in the last 30 days), so it can't be called clear, and **0, not sure** means some of the logs were missing. Point at a
square for the reason. **Hits** and **Not sure** above the grid show only those clients.

Log Analytics allows one person about 200 queries every 30 seconds, so four queries on a hundred clients
take a minute or more. Answers show as they arrive, and **Cancel** keeps those already in.

**Save…** makes a folder with the grid (summary.csv), the rows of each query, and hunt.txt, which
records the time, what was typed and the exact queries. **Edit as one query** takes an open query to One
query, to change it. To write your own hunts, select **My hunts folder**; the note in it explains how.

## Rule tuning

**Rule tuning** shows how many alerts a rule would have raised in each client, before you deploy a
change. It only reads: nothing is saved, changed or deployed.

1. On **Connect**, sign in with your account in the **managing tenant** (your own, not a client's).
   Azure Lighthouse reaches every client from there. Rule tuning then lists every workspace your
   sign-in can see and ticks the ones with Microsoft Sentinel. Clients in the rule library go by
   their library name.
2. Paste a query, or select **Use the Rule builder's rule**. In the Rule builder, **Test in all
   clients…** on Query & schedule does the same. To tune a library rule, open it there first with
   **Edit existing rule…**.
3. Set the schedule, the threshold and the **Test period**, then select **Run test** (F5, or
   Shift+Enter in the Query box).

The test replays the rule: one query for each time it would have run in the test period, each with
that run's own Look back and its own `ago()` and `now()`. Log Analytics itself reads and runs the
query in each client's workspace, so all of KQL works, with that client's own tables, functions and
watchlists. If a client lacks a table, its **Status** says so and the others carry on.

Results stay on screen while you tune. A new **threshold**, **Each run raises** or **Pause after an
alert** is applied at once, without asking Log Analytics again. A new query, schedule or test period
needs another run. **Keep as Before** sets the counts aside, so the next run shows the change for each
client. Select a client to see the runs that would have alerted, and **Show results** to read one.
**Send to Rule builder** takes the tuned rule back to be checked and submitted.

What the numbers mean:

- An alert usually opens one ticket. If the rule groups alerts into incidents there can be fewer
  tickets than alerts, and none if it doesn't create incidents.
- Events that reached the workspace late are counted, though the real run may have missed them.
- A saved function or parser that uses `ago()` or `now()` inside still uses today's time.
- Near real-time rules are tested every 5 minutes, so they may count fewer alerts than they raise.

Log Analytics allows each person 200 queries in 30 seconds, so a big test takes a while: the line
under the clients gives the number of queries and the least time. One test runs at most 6,000. Rules
that run every 5 minutes need a short test period or fewer clients. **Stop** keeps what has finished.

## Onboarding

**Onboarding** adds a client's Sentinel workspace to the rule library: an Azure Lighthouse delegation in the
client's tenant, so the pipeline can reach the workspace from ISI's tenant, and a pull request adding the client's
file (`clients/<folder>/<folder>-workspace-gcc.yml` or `-workspace-commercial.yml`) to the detection repository.

The list on the left is the app's client list (the one on Connect), filtered to the clients the rule library doesn't
have yet; **All clients** shows the rest. Each is marked **Not onboarded**, **Delegation created**, **Pull request
open** or **In library** (the name matches a library client, with or without its -gcc suffix). **Refresh library**
(F5) reads the library again, for example once a pull request has merged.

Select a client, then follow its four steps:

1. **Sign in to the client.** Activate your JIT access first: onboarding needs **Owner** on the client's
   subscription, or **User Access Administrator** plus **Contributor**. With User Access Administrator,
   **Activate Contributor** on Connect adds Contributor (see Connect). **Sign in on Connect** chooses the client
   there; sign in, choose
   its Sentinel workspace, and come back. The step then shows the tenant, subscription, resource group and workspace,
   and **Sign in again**: it signs in to the same client afresh without leaving Onboarding, keeps any Contributor role
   you added (it doesn't ask about removing it), selects the same workspace again and says when it's done. Use it
   after **Activate Contributor**, or whenever a check stops on a permission Azure hasn't applied yet; the stopped
   check's banner offers it too.
2. **Name its client file.** The **Client folder** (lowercase, hyphens) and the **Environment** (GCC or Commercial)
   start from the client's name; the exact file path shows underneath. The file starts with the connection-test
   rule, committed disabled, so the client is selectable in the deploy workflows once the pull request merges.
3. **Check.** Reads the client's tenant and the rule library and lists what Onboard will do: your roles, the
   Managed Services provider, any existing delegation, the workspace, the repository and the shared GitHub
   environments. Nothing changes. If it stops, the reason is in the banner and in red at the end of the plan.
4. **Onboard.** After a check of the same settings, **Onboard client** asks first, then registers the provider if
   needed, creates the delegation, and opens the client-file pull request (it also adds the client to the deploy
   workflows' dropdowns). **Open pull request** opens it. A run that stops partway can be started again: finished
   steps are skipped. Changing the folder or environment after a check asks for another check.

**Session activity** at the foot of the page follows a check or onboarding as it runs: each Azure and GitHub call,
each line the run prints, and the reason if it stops. It holds only Onboarding's work; Connect's Session activity
keeps to Connect's (sign-in, subscriptions, workspaces, Contributor and GitHub sign-in). **Sign in again** notes the
sign-in here, and its steps are in Session activity on Connect.

The managing tenant, the three pipeline group IDs and the shared environment names come from
`desktop-data/settings.json`. GitHub CLI must be signed in with an account that can push to the detection
repository. ISI's own tenant takes the same-tenant path instead (no delegation). Once the pull request merges,
assign the client its baseline rules, such as Silent Log Source Detection, as for any client.

## Onboard a GCC High client

GCC High tenants live in Azure Government, which commercial Lighthouse can't reach, so each
one gets its own pair of pipeline app registrations inside the client's tenant.

This is held back until policy allows it: **Onboard GCC High…** and this section appear only
when `desktop-data/settings.json` has `"gcc_high_onboarding": "on"`. Signing in to a GCC High
tenant works either way.

1. Activate the client's JIT Global Administrator account in CyberQP. In the client's Entra
   admin center (entra.microsoft.us) turn on **Properties > Access management for Azure
   resources** so the account can grant roles.
2. On **Connect**, set the client's tenant to its `.onmicrosoft.us` domain or tenant ID and
   sign in with the JIT account. The app asks Entra which cloud the tenant uses and signs in to
   Azure Government automatically; Session activity says "GCC High tenant detected".
3. Choose the subscription and workspace, then select **Onboard GCC High…** on the Workspace
   card. The button appears only for Azure Government workspaces.
4. Check the client folder name (for example `wingtip`) and select **Preview**. The plan lists
   what already exists and what will be created. Nothing changes.
5. Select **Apply reviewed setup**. The app creates `ISI Sentinel Pipeline - Preview` and
   `ISI Sentinel Pipeline - Deploy`, adds one GitHub trust to each (sentinel-preview and
   sentinel-production), assigns Microsoft Sentinel Reader and Log Analytics Reader to preview
   and Microsoft Sentinel Contributor to deploy on the workspace resource group, and opens the
   target pull request with `tenant_id`, `cloud`, `preview_client_id` and `deploy_client_id`
   filled in. **Open pull request** opens it.
6. Turn **Access management for Azure resources** off again. Merge the PR, then run preview
   for the new target on main.

If a step fails, fix the cause and apply again: finished steps are found and skipped. No
secrets are created. The GitHub trust subject uses the organization's immutable-ID format; if
login fails with AADSTS700213, compare it with **Actions > Inspect Azure trust subject**.

## Check this PC and support info

**Check this PC** at the foot of the sidebar checks what the app needs, without changing
anything on the PC or in any tenant:

- **Azure CLI**: installed, and version 2.76 or later. Azure CLI is asked for its version with
  an empty, temporary settings folder, so your own Azure CLI sign-ins are not touched.
- **GitHub CLI**: installed, and its version. It is needed only for the rule library and for
  submitting rules for approval.
- **GitHub sign-in**: whether GitHub CLI has a signed-in github.com account (GitHub CLI asks
  GitHub to confirm it).
- **Data folder**: the app can save in its data folder (it writes and removes a tiny test file).
- **App version**: the version you are running and, when an update folder is set, whether a
  newer one is waiting there.

Each line says **OK** or **Needs action**, with what to do in plain words, for example asking
your administrator to update Azure CLI. After a tool is installed or updated, close and reopen
the app, then select **Check again**. **Sign in to GitHub**, **Open folder** and **Set update
folder…** appear on the lines they help with.

**Copy support info** (in the sidebar, or at the foot of Check this PC) copies what a support
ticket needs: the app version, the Windows, Python and Tk versions, the data folder, the result
of each check (Azure CLI and GitHub CLI versions included) and the last 100 lines of
`desktop-data/logs/errors.log`. It never includes client names, tenant or subscription IDs,
accounts, tokens or rules: from the error log it keeps each error's type, where in the app it
happened and the first line of its message, with IDs, accounts, quoted names and tokens
removed. A window shows exactly what was copied; paste it into the ticket.

### Update notice

Your team can keep new versions of the app in one folder, such as a team share. Select **Set
update folder…** on the App version line of Check this PC and enter the folder, for example
`\\fileserver\SOC\Sentinel Workspace` (it is kept in `desktop-data/settings.json` as
`update_folder`). Each time the app starts it reads `latest.json` in that folder and, when it
names a newer version than yours, shows a quiet notice at the top of Connect with the folder
and **Open folder**. Get the new version from there, then close the old copy and start the new
one. The app never downloads or installs anything and makes no web requests for this; if the
folder can't be read (off the VPN, say), Session activity says so and nothing else happens.

Whoever publishes a new version copies it to the folder and updates `latest.json`:

```
{"version": "2.2.0", "notes": "Check this PC and Copy support info in the sidebar."}
```

`notes` is optional; up to 240 characters of it are shown after the notice. Clear the folder
in Check this PC to stop checking.

## Navigation and storage

Tab moves through each window in reading order, top to bottom and left to right; read-only
boxes such as Session activity and this guide are Tab stops too, so the arrow and Page keys
scroll them. Enter/Space activates a focused sidebar item or option, and the arrow keys move
within a view switch. Dialogs close with Esc; Enter presses the blue button, except that it
never starts a deployment or a setup that changes a client tenant. Pages scroll at smaller window sizes,
smoothly with a touchpad. The window always fits the screen's work area at any display
scaling (it opens maximised when the default size doesn't fit), reopens where you left it on
whichever monitor that was, and remembers whether it was maximised, even when it is closed
while minimised or Windows signs out. Dialogs open over the window, on its monitor. The header
names the client and workspace on every page (point at it for the tenant and subscription
IDs), the window title and taskbar name the client once a workspace is chosen, and the
sidebar shows the signed-in Microsoft account. The status bar reports Ready or Working; tasks that take more than a moment show a
thin activity line under the header and grey the buttons that start work, while search
boxes and the Rule builder's fields stay usable. Lists show the same line in place of their
rows while they load. The status bar keeps to one line: a long message is shortened with an
ellipsis, and pointing at it shows the full text. When a task fails, a dialog explains what
to do in plain words, with the full message under **Copy details** and, on Connect and Onboarding, in the
page's Session activity.
Empty lists and text areas say what will appear in them and, where it helps, offer the
action that fills them.

If something unexpected goes wrong inside the app, the status bar says so, Session activity
shows the details, and they are also written to `desktop-data/logs/errors.log` (kept under
1 MB) for whoever supports you; **Copy support info** includes its last 100 lines, without
client details. If the app can't start at all, a message says so and the
details go to the same log (or, when that folder can't be written, to `Sentinel Workspace
errors.log` in your temp folder).

Client profiles, settings, drafts and submission records stay in desktop-data. Exports are
written to the folder you choose. The window layout, the last workspace per client and
similar view choices are kept in `desktop-data/ui-state.json`. The exe keeps desktop-data
beside the .exe, or under `%LOCALAPPDATA%\Sentinel Workspace\desktop-data` when that
folder can't be written (for example under Program Files).

## Keyboard shortcuts

- **F1** opens this guide.
- **Ctrl+1** to **Ctrl+7** open Connect, Onboarding, Rules, Rule builder, Audit, Query clients and
  Rule tuning.
- **Ctrl+F** goes to the search box on Rules, Audit, Onboarding and Query clients, or to the client list on Connect.
- **F5** refreshes the current page: subscriptions on Connect, the rules or the library on
  Rules (the workspace rules on Drift), the GitHub sign-in check in the Rule builder, the
  chosen audit on Audit, the rule library on Onboarding, the query on Query clients,
  and the test on Rule tuning.
- **Ctrl+N** starts a new rule, and **Ctrl+S** saves the draft in the Rule builder.
- **Ctrl+Page Down** and **Ctrl+Page Up** move to the next and previous Rule builder step.
- In the Query box, **Tab** indents, **Ctrl+Tab** moves on and **Shift+Enter** runs the test
  query (on Query clients, the query), as in Log Analytics; in other text boxes **Tab** moves on.
- Also in the Query box: **Ctrl+Space** opens the list of completions (**Up**/**Down** choose,
  **Tab** inserts, **Esc** closes), and **Ctrl+.** puts in the suggested spelling at the caret.
- In the Rules page lists, the arrow keys move the selection and **Enter** opens the selected
  rule (Workspace rules and Drift: moves into its details; Rule library: opens it in the Rule
  builder);
  **Ctrl+C** copies the selected rows.
- In a search box, **Enter** or **Down** moves to the first result and **Esc** clears the search.
- In the client list on Connect, type the first letters of a name to choose that client.
- In a dialog, **Enter** presses the blue button (a focused button presses itself) and **Esc**
  closes it. Dialogs that deploy or change a client tenant never start anything from Enter, and
  Enter in a dialog's client list or search box presses nothing.
- Right-click a text box for Cut, Copy, Paste and Select all, a list row for its copy actions,
  or an ID in a details panel to copy it.

## Finding the Microsoft sign-in window

On Windows, the app attempts to bring newly opened Microsoft sign-in windows
forward. If the window remains hidden, click **Bring window forward** in the
waiting panel below Sign in with Microsoft. It is available while authentication is running.
Windows focus restrictions may still require Alt+Tab. Automatic detection covers
Microsoft broker hosts and recognized English Microsoft sign-in titles in Edge,
Chrome, Firefox and Brave; it does not pin your browser permanently above other
applications. No sign-in credentials or page contents are read by this helper.

## Microsoft asks for MFA after sign-in

If Azure returns AADSTS50076, InteractionRequired, or a recognized revoked-session
error, the app asks **Complete Microsoft authentication?**. Select **Open sign-in** to open a fresh
app session for the affected client, using the selected browser/account-window
method and the appropriate Azure management or Microsoft Graph scope. If Azure CLI
provides a supported claims challenge, it is passed through without logging its payload.
Microsoft chooses the required authentication method; the app cannot force a code
entry screen or bypass tenant policies.

After signing in, verify the account, subscription and workspace, then start the
operation again. The failed operation is never replayed automatically. Earlier steps
in a failed operation may already have completed.
The app captures Azure warnings because CLI can emit its claims-challenge command
as a warning. A scoped sign-in and a subsequent sign-in carrying the resource's
actual challenge are separate, bounded recovery attempts. Repeated challenge
payloads cannot cause an endless prompt loop. A Windows sign-in component failure
offers browser recovery; the sign-in method changes only if you accept.

**Changes need MFA.** Azure requires multi-factor authentication for changes made through Azure CLI, such as
**Activate Contributor** or onboarding, even when reading works without it. A **Windows account** sign-in can come
back without MFA, so a change then fails with AADSTS50076 however often you sign in again that way. When that
happens the prompt says so and offers the browser instead; if you accept, the app keeps using **Browser** for that
client (it's switched back each time you choose the client or restart the app). If the browser then shows **Bad
Request – Request Too Long**, copy the sign-in address into a private (Incognito) window and finish there: Chrome
is sending sign-in data for every work account Windows holds. `dsregcmd /ListAccounts` lists them;
`dsregcmd /CleanupAccounts` removes all of them (the PC stays joined; Office apps may ask you to sign in again).

If authentication still fails, update Azure CLI (2.76.0 or later is required),
restart the app and check the client's Entra sign-in logs using the correlation ID
and UTC timestamp shown in the error. Inspect Authentication Details and Conditional
Access results for Azure CLI / Windows Azure Service Management API. Your
administrator may need to enforce MFA at sign-in or resolve the account's MFA or
cross-tenant policy requirements; do not disable those requirements to complete setup.

An empty subscription list does not prove the account has no Azure permissions.
The app retains CLI sign-in warnings, including failures for particular tenants.
Enter the client tenant ID and use the same authorized identity as in Azure portal.
When CLI sign-in itself succeeds but returns no subscriptions, **Can't see a
subscription?** remains available using the subscription ID from the portal.
A terminal az login uses a separate cache and does not refresh this app's session.

References: [Azure CLI interactive sign-in](https://learn.microsoft.com/en-us/cli/azure/authenticate-azure-cli-interactively),
[login scopes and claims challenges](https://learn.microsoft.com/en-us/cli/azure/reference-index#az-login).

MFA challenge troubleshooting: [Microsoft guidance](https://learn.microsoft.com/en-us/cli/azure/use-azure-cli-successfully-troubleshooting#troubleshooting-multifactor-authentication-mfa).

## Account and tenant errors

For `AADSTS50020`, `AADSTS50034`, or `AADSTS51004`, verify the saved tenant and the
current CyberQP account. Select **Use another account** in Microsoft's window if
it selected the wrong account. These are account/tenant failures, not RBAC
propagation. The app preserves Microsoft's error code for troubleshooting and
cannot create or reactivate an account missing from that tenant.
