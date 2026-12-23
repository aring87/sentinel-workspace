"""One KQL query against several clients at once: each library target's workspace, queried with the current
sign-in (Lighthouse reaches every delegated workspace from the managing tenant). Read-only: the Log Analytics
query API is the only thing called, through log_analytics, so a hundred clients don't start Azure CLI a hundred times.

Each workspace is queried by its ID, so nothing switches Azure CLI's current subscription and several run at
once. A client that fails, or that this sign-in can't reach, keeps its place in the answer with the reason;
it never stops the others."""
import csv
import json
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from .audit_evidence import csv_value
from .auth_recovery import AuthenticationRequired
from .desktop_backend import Stop, guid, require
from .log_analytics import WORKERS, Cancelled, LogAnalytics
from .query_runner import TIMED_OUT, capped_query, iso_duration, read_result

ROW_LIMITS = (100, 500, 1000, 5000)  # Rows per client to choose from.
HOUR, DAY = 3600, 86400
RANGES = {"Last hour": HOUR, "Last 4 hours": 4 * HOUR, "Last 24 hours": DAY, "Last 3 days": 3 * DAY,
          "Last 7 days": 7 * DAY, "Last 14 days": 14 * DAY, "Last 30 days": 30 * DAY, "Last 90 days": 90 * DAY}
PUBLIC_CLOUD = "AzureCloud"
SIGN_IN = "Sign in needed"
GOVERNMENT = ("You're signed in to Azure Government (GCC High). Querying clients works in Azure public cloud only: sign "
              "in with the account that reaches the clients.")

OK, FAILED, CANCELLED, SKIPPED = "ok", "failed", "cancelled", "skipped"

# query_runner's name for a problem -> (a few words for the lists, what to do about it).
ADVICE = {
    "Test query syntax error": ("Syntax error", "Log Analytics couldn't read the query. Fix it at the place named, then "
                                "run it again."),
    "Test query semantic error": ("Table or column missing", "This workspace doesn't have a table, column or function the "
                                  "query uses. Leave this client out, or read the table through union isfuzzy=true so "
                                  "clients without it return no rows."),
    "Test query access denied": ("No access", "This sign-in can't run queries in the workspace. Check that the client's "
                                 "Lighthouse delegation gives you Log Analytics Reader or Microsoft Sentinel Reader, or "
                                 "sign in to the tenant that can reach it."),
    "Test query workspace not found": ("Workspace not found", "Log Analytics couldn't find the workspace. Check the "
                                       "workspace ID in the client's target file, and that the workspace still exists."),
    TIMED_OUT: ("Timed out", "The query took too long here. Filter earlier, choose a shorter time range, or run it on "
                "this client alone."),
    SIGN_IN: (SIGN_IN, "Microsoft wants a fresh sign-in. Sign in again on Connect, then run the query again."),
    "Throttled": ("Too many queries", "Log Analytics is limiting your queries. Wait a minute, then run this client again."),
}


# ---------------------------------------------------------------- clients
def roster(snapshot, subscriptions=None):
    """One row per library target, by name: dict(target, client, workspace, workspace_id, enabled, blocked, why,
    note, raw). ``raw`` is the target file, which says where the workspace is. ``blocked`` is the few words saying why the client can't be queried ('' when it can) and ``why``
    what to do about it; ``note`` warns about one that may fail. ``subscriptions`` are the IDs the sign-in
    lists, or None when that isn't known: a client outside them is still tried, as the list can be behind."""
    seen = None if subscriptions is None else {str(item).lower() for item in subscriptions}
    rows = []
    for client in (snapshot or {}).get("clients", []):
        azure = (client.get("raw") or {}).get("azure") or {}
        row = dict(target=client["target"], client=client.get("name") or "", enabled=client.get("state") == "Enabled",
                   workspace=str(azure.get("workspace_name") or ""), workspace_id="", blocked="", why="", note="",
                   raw=client.get("raw") or {})
        cloud = azure.get("cloud") or PUBLIC_CLOUD
        try: row["workspace_id"] = guid(azure.get("workspace_id"), "workspace ID")
        except Stop: pass
        if cloud != PUBLIC_CLOUD:
            row.update(blocked="GCC High" if cloud == "AzureUSGovernment" else "Another Azure cloud",
                       why="It is in Azure Government, which the sign-in for the other clients can't reach. Run the "
                           "query in the client's own Azure portal (portal.azure.us)."
                       if cloud == "AzureUSGovernment" else f"It is in {cloud}; only Azure public cloud can be queried here.")
        elif not row["workspace_id"]:
            row.update(blocked="No workspace ID", why=f"Its target file ({client.get('path') or 'in the library'}) names no "
                                                      "workspace ID. Ask an engineer to add azure.workspace_id.")
        elif seen is not None and azure.get("subscription_id") and str(azure["subscription_id"]).lower() not in seen:
            row["note"] = "May lack access"  # Its subscription isn't visible to this sign-in.
        rows.append(row)
    return sorted(rows, key=lambda row: row["target"].casefold())


PLACE = ("tenant_id", "subscription_id", "resource_group", "workspace_name")


def placed(raw, found):
    """A target file ``raw`` with what it leaves out about where its workspace is, from ``found`` (rule_tuning.find_clients)."""
    azure = raw.get("azure") if isinstance(raw.get("azure"), dict) else {}
    match = next((client for client in found if client["workspace_id"].lower() == str(azure.get("workspace_id") or "").lower()), None)
    if match is None: return raw
    known = {key: match.get("workspace" if key == "workspace_name" else key) or "" for key in PLACE}
    return dict(raw, azure=dict(azure, **{key: value for key, value in known.items() if value and not azure.get(key)}))


def delegated(found, rows):
    """Rows, as roster's, for the Sentinel workspaces the sign-in reaches (rule_tuning.find_clients) that none of
    ``rows`` names: clients delegated through Lighthouse that the library doesn't have yet.

    Ticks and answers are kept by target, so no two may share one. Many tenants keep Azure's own "Azure subscription 1":
    those are told apart by workspace, then by workspace ID, ahead of the shared name so that a narrow list shows it."""
    known, taken, extra = {row["workspace_id"].lower() for row in rows}, {row["target"].casefold() for row in rows}, []
    found = [client for client in found if client["sentinel"] and client["workspace_id"].lower() not in known]
    ways = (lambda client: client["name"], lambda client: f"{client['workspace']} / {client['name']}",
            lambda client: f"{client['workspace']} {client['workspace_id'][:8]} / {client['name']}",
            lambda client: f"{client['workspace']} {client['workspace_id']} / {client['name']}")
    names, unnamed = {}, found
    for way in ways:
        count = Counter(way(client).casefold() for client in unnamed)
        single = [client for client in unnamed if count[way(client).casefold()] == 1 and way(client).casefold() not in taken]
        names.update((client["workspace_id"], way(client)) for client in single)
        taken |= {way(client).casefold() for client in single}
        unnamed = [client for client in unnamed if client["workspace_id"] not in names]
    for client in found:
        extra.append(dict(target=names[client["workspace_id"]], client=client["subscription"], workspace=client["workspace"], enabled=True, blocked="",
                          workspace_id=client["workspace_id"], raw=placed(dict(azure=dict(workspace_id=client["workspace_id"])), [client]), note="Not in library", why=(
                              "Your sign-in reaches this Sentinel workspace, but no client file in the rule library names it. "
                              "It is queried like the others.\n\n"
                              f"Subscription: {client['subscription']}\nWorkspace: {client['workspace']}\n"
                              f"Workspace ID: {client['workspace_id']}")))
    return extra


def unread_files(snapshot):
    """The client files the library couldn't read, so whose clients aren't in the list at all."""
    known = {client.get("path") for client in (snapshot or {}).get("clients", [])}
    paths = (str(issue).split(": ")[0] for issue in (snapshot or {}).get("issues", []))
    return sorted({path for path in paths if path.startswith("clients/") and path not in known})


# ---------------------------------------------------------------- running
RENDER = re.compile(r"\s*\|\s*render\s+\w+\s*(?:(?:with\s*)?\([^()]*\))?\s*$", re.I)


def prepared(query, limit):
    """The query with its row cap. A final render step is left out: results are listed here, not drawn, and
    KQL allows nothing (so no cap) after it."""
    text, _, cap = capped_query(query, limit).rpartition("\n")
    return RENDER.sub("", text) + "\n" + cap


def problem_of(error):
    """The ADVICE entry's name for ``error``, or None."""
    text = str(error).lower()
    if isinstance(error, AuthenticationRequired) or "az login" in text or re.search(r"\baadsts\d+", text): return SIGN_IN
    if "too many requests" in text or "throttl" in text: return "Throttled"
    return getattr(error, "problem", None)


def outcome(client, status, label, message="", **found):
    """What came of one client: ``label`` in a few words, ``message`` what to do, ``raw`` Azure's full answer."""
    return dict(dict(client=client, status=status, label=label, message=message, raw="", columns=[], rows=[], more=False,
                     partial=None, elapsed=0.0, problem=None), **found)


def failed(client, error, elapsed=0.0):
    label, advice = ADVICE.get(problem_of(error), ("Didn't run", ""))
    raw = getattr(error, "raw", None) or str(error) or type(error).__name__
    detail = getattr(error, "detail", None) or (raw.strip().splitlines() or [""])[0]
    message = (advice + " " if advice else "") + ("Log Analytics: " + detail if label != SIGN_IN else "")
    return outcome(client, FAILED, label, message.strip(), raw=raw, elapsed=elapsed, problem=problem_of(error))


def rows_label(result):
    count = len(result["rows"])
    return ("No rows" if not count else f"{count:,} row" + ("" if count == 1 else "s")) + \
        (", cut off" if result["more"] else "") + (", incomplete" if result["partial"] else "")


def service(session, cancel):
    """The Log Analytics service for one run. A query that got no answer in time isn't asked again: it would only
    keep the other clients waiting."""
    logs = LogAnalytics(session, cancel)
    logs.retry_timeouts = False
    return logs


def query_client(logs, client, text, seconds, limit):
    """One client's outcome: its rows (raw values, at most ``limit``), or why there are none."""
    started = time.monotonic()
    try:
        response = logs.query(client["workspace_id"], text, iso_duration(seconds))
        # No answer at all (None) is a workspace that never received any data.
        columns, rows, more, partial = ([], [], False, None) if response is None else \
            read_result(response, limit, value=lambda value: value)
    except Cancelled:
        return outcome(client, CANCELLED, "Cancelled", "Cancelled before it answered.")
    except Exception as error:  # One client never stops the others.
        return failed(client, error, time.monotonic() - started)
    result = outcome(client, OK, "", columns=columns, rows=rows, more=more, partial=partial,
                     elapsed=time.monotonic() - started)
    result["label"] = rows_label(result)
    return result


def split(clients):
    """(outcomes, clients to query): an outcome by target for each client that isn't queried, being blocked or sharing
    its workspace with one before it, and the others in order."""
    require(len({client["target"] for client in clients}) == len(clients),  # One's answer would replace the other's.
            "Two clients in the list have the same name, so their results can't be told apart. Nothing was queried.")
    results, asked = {}, {}
    for client in clients:
        if client["blocked"]:
            results[client["target"]] = outcome(client, SKIPPED, client["blocked"], client["why"])
        elif client["workspace_id"] in asked:
            first = asked[client["workspace_id"]]["target"]
            results[client["target"]] = outcome(client, SKIPPED, "Same workspace as " + first,
                                                f"Its target file names the same workspace as {first}, so it was queried "
                                                "once. The rows are under that client.")
        else:
            asked[client["workspace_id"]] = client
    return results, list(asked.values())


def ready(session, logs):
    """Check the sign-in once, before the first query: raises Stop for Azure Government and AuthenticationRequired
    when Microsoft wants a fresh sign-in, rather than once for each client."""
    require((session.az("cloud", "show") or {}).get("name") == PUBLIC_CLOUD, GOVERNMENT)
    logs.access()


def run(session, clients, query, seconds, limit, cancel=None, progress=None, workers=WORKERS):
    """Run ``query`` on every one of ``clients`` (roster rows) over the last ``seconds``, ``workers`` at a time,
    and return an outcome for each, in the same order. ``progress(target, outcome)`` is called from the worker
    threads: with None as a client's query is sent, then with what came of it. Setting ``cancel`` stops the
    queries under way and those still waiting; clients that had answered keep their rows.

    A blocked client is reported, not queried, and a workspace two targets share is queried once."""
    require(session is not None, "Sign in on Connect first.")
    text = prepared(query, limit)
    require(limit in ROW_LIMITS, "Choose one of the row limits.")
    cancel, progress = cancel or threading.Event(), progress or (lambda target, result: None)
    results, asked = split(clients)
    logs = service(session, cancel)
    if asked and not cancel.is_set(): ready(session, logs)

    def one(client):
        if cancel.is_set():
            result = outcome(client, CANCELLED, "Cancelled", "Cancelled before its query was sent.")
        else:
            progress(client["target"], None)
            result = query_client(logs, client, text, seconds, limit)
        progress(client["target"], result)
        return result

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for client, result in zip(asked, pool.map(one, asked)): results[client["target"]] = result
    return [results[client["target"]] for client in clients]


# ---------------------------------------------------------------- results
def combine(outcomes, labels=("Client",)):
    """The outcomes' columns as one list: every column any client returned, by name, in the order first seen.
    A query column named like one of ``labels`` (the columns added beside the rows) is told apart."""
    names = []
    for result in outcomes:
        names += [name for name in result["columns"] if name not in names]
    return names, [name + " (query)" if name in labels else name for name in names]


def aligned(result, names):
    """One client's rows as lists in the order of ``names``; None where the client has no such column."""
    place = {name: index for index, name in enumerate(result["columns"])}
    order = [place.get(name) for name in names]
    return [[None if index is None else row[index] for index in order] for row in result["rows"]]


def shares(counts, room):
    """How many of each client's rows to show so that ``room`` rows hold them: every client the same share,
    and what a client with fewer rows leaves goes to the others."""
    shown, waiting = [0] * len(counts), sorted(range(len(counts)), key=lambda index: counts[index])
    for position, index in enumerate(waiting):
        shown[index] = min(counts[index], room // (len(waiting) - position))
        room -= shown[index]
    return shown


CSV_LABELS = ("Client target", "Client", "Workspace", "Status")


def value_text(value):
    """A result value for the CSV: whole, as Log Analytics gave it. Only text can hold a formula, so only text
    is escaped; a negative number stays a number."""
    if value is None: return ""
    if isinstance(value, bool): return "true" if value else "false"
    if isinstance(value, (int, float)): return value
    if isinstance(value, (dict, list)): return csv_value(json.dumps(value, separators=(",", ":"), ensure_ascii=False))
    return csv_value(value)


def write_csv(path, outcomes):
    """Every row, labelled with its client, and one line for each client without rows, so the file says what
    came of all of them. Status repeats on each row whether that client's rows were cut off."""
    names, headings = combine(outcomes, CSV_LABELS)
    with open(path, "w", newline="", encoding="utf-8-sig") as stream:  # The mark lets Excel read accents.
        writer = csv.writer(stream)
        writer.writerow(list(CSV_LABELS) + [csv_value(name) for name in headings])
        for result in outcomes:
            client = result["client"]
            status = result["label"] if result["status"] == OK else \
                {FAILED: "Failed: ", SKIPPED: "Not queried: ", CANCELLED: ""}[result["status"]] + result["label"]
            lead = [csv_value(client["target"]), csv_value(client["client"]), csv_value(client["workspace"]), status]
            for row in aligned(result, names) or [[None] * len(names)]:
                writer.writerow(lead + [value_text(value) for value in row])
