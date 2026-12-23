"""How many alerts a scheduled rule would have raised in each client's workspace: the rule's own KQL, run by Log
Analytics once for every time the rule would have run in the test period. Read-only.

Everything uses one sign-in in the managing tenant: Azure Lighthouse delegates every client's workspace to it, so
the workspaces are found with Azure Resource Graph and queried by their workspace IDs.

Each past run is one query. The API's timespan gives it the Look back window that run had, and ago() and now() in the
query are written out as that run's time, since Log Analytics' own clock can't be set back. Log Analytics returns only
the number of results, so the threshold, alert grouping and suppression are applied here (alerts()) and can be changed
without asking it again.

What this can't know: events that arrived late are counted although the real run may have missed them, and a saved
function or parser that calls ago() or now() inside still sees today's clock."""
import csv
import json
import re
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from . import kql_check
from . import query_runner as runner
from .audit_evidence import ARM, LOGS
from .desktop_backend import Stop, guid, require
from .tenant_access import NoRedirect

# Log Analytics' limits for one user: 5 queries at once and 200 in 30 seconds, across every workspace.
WORKERS = 5
RATE, RATE_SECONDS = 180, 30  # A little under the limit: the analyst may have the portal open too.
MAX_QUERIES = 6000            # One test. At the rate above that is at least 17 minutes.
TIMEOUT = 180                 # Seconds Log Analytics may take over one query.
RETRIES = 4                   # Tries again after "too many requests" or a passing server fault.
GIVE_UP = 5                   # Failed runs in a row after which a client's remaining runs are skipped.
MIN_FREQUENCY, MAX_SCHEDULE = 300, 14 * 86400  # Sentinel's own limits for a scheduled rule.
MAX_ALERTS_PER_RUN = 150      # Sentinel's cap when each result raises an alert.
SAMPLE_ROWS = 50
GRAPH = ARM + "/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01"
GRAPH_SUBSCRIPTIONS, GRAPH_PAGES = 1000, 50
GOVERNMENT = "Rule tuning reads Azure public cloud workspaces only."
WORKSPACES = ("resources | where type =~ 'microsoft.operationalinsights/workspaces' "
              "| project id, name, subscriptionId, resourceGroup, customerId = tostring(properties.customerId) | order by id asc")
SENTINEL = ("resources | where type =~ 'microsoft.operationsmanagement/solutions' and name startswith 'SecurityInsights(' "
            "| project id, workspace = tostring(properties.workspaceResourceId) | order by id asc")
OPERATORS = {"GreaterThan": lambda count, limit: count > limit, "LessThan": lambda count, limit: count < limit,
             "Equal": lambda count, limit: count == limit, "NotEqual": lambda count, limit: count != limit}
DONE, STOPPED = "Done", "Stopped"


class Cancelled(Exception):
    """The analyst stopped the test."""


# ------------------------------------------------------------------ clients
def graph(session, query, subscriptions):
    """Every row Azure Resource Graph has for ``query`` in ``subscriptions``."""
    rows = []
    for first in range(0, len(subscriptions), GRAPH_SUBSCRIPTIONS):
        token = None
        for _ in range(GRAPH_PAGES):
            options = {"resultFormat": "objectArray", "$top": 1000}
            if token: options["$skipToken"] = token
            # In a file: KQL's quotes and pipes never pass through a command line.
            body = Path(session.folder) / ("graph-" + uuid.uuid4().hex + ".json")
            body.write_text(json.dumps({"subscriptions": subscriptions[first:first + GRAPH_SUBSCRIPTIONS], "query": query,
                                        "options": options}), encoding="ascii")
            try:
                page = session.az("rest", "--method", "post", "--url", GRAPH, "--body", "@" + str(body),
                                  "--resource", ARM + "/") or {}
            finally:
                try: body.unlink()
                except OSError: pass
            require(isinstance(page.get("data"), list), "Azure Resource Graph returned an unexpected answer.")
            rows += page["data"]; token = page.get("$skipToken")
            if not token: break
        else:
            raise Stop("Azure Resource Graph returned more pages than this view reads.")
    return rows


def library_names(snapshot):
    """Workspace ID -> the client target's name in the rule library."""
    names = {}
    for client in (snapshot or {}).get("clients", []):
        workspace = str(((client.get("raw") or {}).get("azure") or {}).get("workspace_id") or "").lower()
        if workspace: names.setdefault(workspace, client["target"])
    return names


def find_clients(session, subscriptions, snapshot=None):
    """The Log Analytics workspaces in ``subscriptions`` (account rows, as the sign-in lists them), Sentinel ones
    first: dicts of name, workspace, workspace_id, subscription and sentinel. A workspace is named by its rule
    library target when it has one, else by its subscription."""
    require((session.az("cloud", "show") or {}).get("name") == "AzureCloud", GOVERNMENT)
    titles = {row["id"].lower(): row.get("name") or row["id"] for row in subscriptions}
    require(titles, "Your sign-in can't see any Azure subscriptions.")
    found = graph(session, WORKSPACES, list(titles))
    sentinel = {str(row.get("workspace", "")).lower() for row in graph(session, SENTINEL, list(titles))}
    names, clients = library_names(snapshot), {}
    for row in found:
        try: workspace_id = guid(str(row.get("customerId") or ""), "workspace ID").lower()
        except Stop: continue
        title = titles.get(str(row.get("subscriptionId", "")).lower(), "")
        clients[workspace_id] = dict(name=names.get(workspace_id) or title or row["name"], workspace=row["name"],
                                     workspace_id=workspace_id, subscription=title,
                                     sentinel=workspace_id in names or str(row.get("id", "")).lower() in sentinel)
    return sorted(clients.values(), key=lambda c: (not c["sentinel"], c["name"].casefold(), c["workspace"].casefold()))


# ------------------------------------------------------------------ the query
def stamp(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def at_time(query, moment):
    """``query`` as a run at ``moment`` would have read it: ago(x) and now() written out as that time. Text in
    quotes and comments, and names that only contain the words, are left alone."""
    text = str(query or "").replace("\r\n", "\n")
    found, clock, edits = kql_check.tokens(text), "datetime(" + stamp(moment) + ")", []
    for index, token in enumerate(found[:-1]):
        opening = found[index + 1]
        if token.kind != "word" or token.text not in ("ago", "now") or opening.text != "(": continue
        if index and found[index - 1].text == ".": continue
        depth = 0
        for position in range(index + 1, len(found)):
            depth += (found[position].kind == "open") - (found[position].kind == "close")
            if depth == 0: break
        else: continue  # Never closed: Log Analytics explains that better.
        closing = found[position]
        if token.text == "now" and position == index + 2:
            edits.append((token.start, closing.start + 1, clock)); continue
        sign = " - (" if token.text == "ago" else " + ("
        edits.append((token.start, opening.start + 1, "(" + clock + sign)); edits.append((closing.start, closing.start + 1, "))"))
    for start, end, new in sorted(edits, reverse=True): text = text[:start] + new + text[end:]
    return text


def counted(query):
    return runner.trimmed_query(query) + "\n| count"


def schedule(period, frequency, lookback, end):
    """(start, end) of each run's Look back window in the ``period`` before ``end``, oldest first."""
    require(MIN_FREQUENCY <= frequency <= MAX_SCHEDULE, "Run every must be between 5 minutes and 14 days.")
    require(frequency <= lookback <= MAX_SCHEDULE, "Look back must be at least as long as Run every, up to 14 days.")
    require(frequency <= period, "The test period is shorter than Run every, so the rule wouldn't run in it.")
    ends = [end - timedelta(seconds=frequency * back) for back in range(period // frequency)]
    return [(moment - timedelta(seconds=lookback), moment) for moment in reversed(ends)]


# ------------------------------------------------------------------ Log Analytics
class Pace:
    """Lets at most RATE queries start in any RATE_SECONDS, and none while Log Analytics has asked for a pause."""

    def __init__(self, rate=RATE, seconds=RATE_SECONDS, clock=time.monotonic):
        self.rate, self.seconds, self.clock = rate, seconds, clock
        self.started, self.resume, self.lock = deque(), 0, threading.Lock()

    def delay(self):
        """Seconds to wait before trying again; 0 takes a place now."""
        with self.lock:
            now = self.clock()
            if now < self.resume: return self.resume - now
            while self.started and now - self.started[0] >= self.seconds: self.started.popleft()
            if len(self.started) >= self.rate: return self.seconds - (now - self.started[0])
            self.started.append(now)
            return 0

    def pause(self, seconds):
        with self.lock: self.resume = max(self.resume, self.clock() + seconds)

    def wait(self, cancel):
        while True:
            if cancel.is_set(): raise Cancelled()
            seconds = self.delay()
            if not seconds: return
            cancel.wait(min(seconds, 1))


def post(url, token, payload, timeout):
    """(HTTP status, headers, body text) of one query. Starting Azure CLI for each of a thousand queries would take
    longer than the queries, so they go straight to Log Analytics with the CLI session's token."""
    request = Request(url, data=json.dumps(payload).encode("utf-8"), method="POST",
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                               "Prefer": f"wait={timeout}"})
    try:
        with build_opener(NoRedirect).open(request, timeout=timeout + 15) as response:
            return response.status, response.headers, response.read().decode("utf-8", "replace")
    except HTTPError as error:
        return error.code, error.headers, error.read().decode("utf-8", "replace")


class LogAnalytics:
    """Queries any workspace the sign-in reaches. The access token stays in memory, for this one test."""

    def __init__(self, session, cancel=None, pace=None, send=post):
        self.session, self.cancel = session, cancel or threading.Event()
        self.pace, self.send = pace or Pace(), send
        self.token, self.lock = None, threading.Lock()

    def access(self, refused=None):
        """The token, asked for once and again only when Log Analytics ``refused`` the one held."""
        with self.lock:
            if self.token is None or self.token == refused:
                answer = self.session.az("account", "get-access-token", "--resource", LOGS) or {}
                require(answer.get("accessToken"), "Azure returned no access token for Log Analytics. Sign in again.")
                self.token = answer["accessToken"]
            return self.token

    def query(self, workspace_id, text, timespan, timeout=TIMEOUT):
        """The API's JSON answer, None when the workspace has no data at all (HTTP 204). Raises QueryFailed with
        Log Analytics' reason, or Cancelled."""
        url = LOGS + "/v1/workspaces/" + guid(workspace_id, "workspace ID") + "/query"
        payload, refused = {"query": text, "timespan": timespan}, None
        for attempt in range(RETRIES + 1):
            self.pace.wait(self.cancel)
            token = self.access(refused)
            try: status, headers, body = self.send(url, token, payload, timeout)
            except (TimeoutError, URLError, HTTPException, OSError) as error:
                status, headers, body = 0, {}, "No answer from Log Analytics: " + str(getattr(error, "reason", error))
            if status == 204: return None
            if status == 200:
                try: return json.loads(body)
                except ValueError: raise Stop("Log Analytics returned an answer that couldn't be read.") from None
            if status == 401 and refused is None: refused = token; continue
            if status in (0, 429, 500, 502, 503) and attempt < RETRIES:
                try: wait = float((headers or {}).get("Retry-After") or 0)
                except ValueError: wait = 0
                wait = min(max(wait, 5 * (attempt + 1)), 60)
                if status == 429: self.pace.pause(wait)
                else: self.cancel.wait(wait)
                continue
            break
        raise runner.failure(body or f"Log Analytics answered with HTTP {status}.")

    def count(self, workspace_id, query, window):
        """How many results ``query`` returned for the run whose Look back is ``window``."""
        answer = self.query(workspace_id, counted(at_time(query, window[1])), stamp(window[0]) + "/" + stamp(window[1]))
        if answer is None: return 0
        _, rows, _, partial = runner.read_result(answer, 1)
        require(not partial and rows and rows[0][0].isdigit(), "Log Analytics returned only part of the answer.")
        return int(rows[0][0])

    def rows(self, workspace_id, query, window, limit=SAMPLE_ROWS):
        """dict(columns, rows, more) for one run, at most ``limit`` rows."""
        answer = self.query(workspace_id, runner.capped_query(at_time(query, window[1]), limit),
                            stamp(window[0]) + "/" + stamp(window[1]))
        if answer is None: return dict(columns=[], rows=[], more=False, partial=None)
        columns, rows, more, partial = runner.read_result(answer, limit)
        return dict(columns=columns, rows=rows, more=more, partial=partial)

    def check(self, workspace_id, query):
        """Have Log Analytics read the query as it was written, so the line and column in its answer are the
        analyst's own, over a few minutes of data. Raises QueryFailed when it can't run there."""
        self.query(workspace_id, counted(query), "PT5M")


def short(error):
    detail = getattr(error, "detail", None) or str(error)
    return (detail.strip().splitlines() or [type(error).__name__])[0][:300]


def test_rule(logs, clients, query, windows, progress=lambda done, total: None, finished=lambda result: None):
    """One result per client, in the clients' order: dict(client, runs=[(run time, results or None)], status).
    ``finished`` is given each as it completes, on a worker thread.

    A syntax error stops everything (QueryFailed): it is the same everywhere. A client whose workspace lacks a table,
    or that can't be read, gets the reason as its status and never stops the others."""
    require(clients, "Tick at least one client.")
    total = len(clients) * len(windows)
    require(total <= MAX_QUERIES, f"That is {total:,} queries; one test runs at most {MAX_QUERIES:,}. Choose a shorter "
                                  "test period or fewer clients.")
    counted(query)  # An empty query or a trailing | is explained before anything is sent.
    lock, done, syntax = threading.Lock(), [0], []

    def step(number=1):
        with lock:
            done[0] += number; now = done[0]
        progress(now, total)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        def ready(client):
            if logs.cancel.is_set() or syntax: return STOPPED
            try: logs.check(client["workspace_id"], query)
            except Cancelled: return STOPPED
            except runner.QueryFailed as error:
                if error.problem == "Test query syntax error": syntax.append(error)
                return "Couldn't run: " + short(error)
            except Stop as error: return "Couldn't run: " + short(error)
            return None

        logs.access()  # A fresh sign-in, if Microsoft wants one, is asked for here rather than once per client.
        first = ready(clients[0])  # Alone: a mistake in the query costs one request, not one per client.
        if syntax: raise syntax[0]
        problems = [first] + list(pool.map(ready, clients[1:]))
        if syntax: raise syntax[0]

        def run(client, window, streak):
            if logs.cancel.is_set() or streak[0] >= GIVE_UP: return None, None
            try: count = logs.count(client["workspace_id"], query, window)
            except Cancelled: return None, None
            except Stop as error:
                streak[0] += 1; step()
                return None, short(error)
            streak[0] = 0; step()
            return count, None

        waiting = []
        for client, problem in zip(clients, problems):
            streak = [0]
            if problem: step(len(windows))
            waiting.append([] if problem else [pool.submit(run, client, window, streak) for window in windows])
        results = []
        for client, problem, futures in zip(clients, problems, waiting):
            answers = [future.result() for future in futures]
            runs = [(window[1], count) for window, (count, _) in zip(windows, answers)]
            missing = sum(count is None for _, count in runs)
            reasons = [reason for _, reason in answers if reason]
            status = problem or (STOPPED if missing and logs.cancel.is_set() else
                                 f"{missing} of {len(runs)} runs failed: {reasons[0]}" if missing else DONE)
            results.append(dict(client=client, runs=runs, status=status)); finished(results[-1])
    return results


# ------------------------------------------------------------------ alerts
def alerts(runs, operator="GreaterThan", threshold=0, per_result=False, suppress=0):
    """What Sentinel would have raised for ``runs`` (run time, results), oldest first: dict(alerts, fired, ran, peak,
    times). ``per_result`` raises one alert for each result, up to 150 a run; ``suppress`` is the seconds the rule
    stops running after an alert. Runs that couldn't be read count as neither run nor fired."""
    total, times, ran, peak, quiet = 0, [], 0, 0, None
    for moment, count in runs:
        if count is None: continue
        peak = max(peak, count)
        if quiet is not None and moment < quiet: continue
        ran += 1
        if not OPERATORS[operator](count, threshold): continue
        total += min(max(count, 1), MAX_ALERTS_PER_RUN) if per_result else 1
        times.append(moment)
        if suppress: quiet = moment + timedelta(seconds=suppress)
    return dict(alerts=total, fired=len(times), ran=ran, peak=peak, times=times)


def error_place(detail):
    """(line, column) from Log Analytics' "… on line [2,14]", as an editor counts (line from 1, column from 0)."""
    match = re.search(r"\[(\d+),\s*(\d+)\]", str(detail or "")) or re.search(r"line (\d+), position (\d+)", str(detail or ""))
    return (int(match[1]), int(match[2])) if match else None


def write_csv(path, rows):
    """``rows``: dicts with the keys of HEADINGS."""
    with open(path, "w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(HEADINGS), extrasaction="ignore")
        writer.writerow(HEADINGS); writer.writerows(rows)


HEADINGS = dict(name="Client", workspace="Workspace", alerts="Alerts", per_day="Alerts per day", before="Before",
                change="Change", fired="Runs that alerted", ran="Runs", peak="Most results in a run", status="Status")


def now():
    """The end of a test: this minute, less the five minutes Sentinel itself waits for data to arrive."""
    return datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=5)
