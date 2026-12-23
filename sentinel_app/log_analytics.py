"""Log Analytics queries by the hundred, on any workspace the sign-in reaches: what Rule tuning and Query clients run on.

Starting Azure CLI for each query takes longer than most queries, so Azure CLI is asked once for an access token and
the queries go straight to the Log Analytics query API, which only reads. They keep under Microsoft's limits for one
user, wait when told to, and are tried again after a passing fault."""
import json
import threading
import time
from collections import deque
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from . import query_runner as runner
from .audit_evidence import LOGS
from .desktop_backend import Stop, guid, require
from .tenant_access import NoRedirect

# Log Analytics' limits for one user: 5 queries at once and 200 in 30 seconds, across every workspace.
WORKERS = 5
RATE, RATE_SECONDS = 180, 30  # A little under the limit: the analyst may have the portal open too.
TIMEOUT = 180                 # Seconds Log Analytics may take over one query.
RETRIES = 4                   # Tries again after "too many requests" or a passing server fault.


class Cancelled(Exception):
    """The analyst stopped the run."""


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
    """Queries any workspace the sign-in reaches. The access token stays in memory, for this one run."""

    retry_timeouts = True  # Ask again when no answer came in time. Each try can take three minutes.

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

    def answer(self, url, token, payload, timeout):
        """What ``send`` returns, or Cancelled as soon as the analyst stops the run: the request under way is left to
        finish by itself, since it only reads."""
        found, ended = {}, threading.Event()
        def ask():
            try: found["answer"] = self.send(url, token, payload, timeout)
            except BaseException as error: found["error"] = error
            finally: ended.set()
        threading.Thread(target=ask, daemon=True).start()
        while not ended.wait(0.1):
            if self.cancel.is_set(): raise Cancelled()
        if "error" in found: raise found["error"]
        return found["answer"]

    def query(self, workspace_id, text, timespan, timeout=TIMEOUT):
        """The API's JSON answer, None when the workspace has no data at all (HTTP 204). Raises QueryFailed with
        Log Analytics' reason, or Cancelled."""
        url = LOGS + "/v1/workspaces/" + guid(workspace_id, "workspace ID") + "/query"
        payload, refused = {"query": text, "timespan": timespan}, None
        for attempt in range(RETRIES + 1):
            self.pace.wait(self.cancel)
            token = self.access(refused)
            late = False
            try: status, headers, body = self.answer(url, token, payload, timeout)
            except (TimeoutError, URLError, HTTPException, OSError) as error:
                reason = getattr(error, "reason", error)
                late = isinstance(reason, TimeoutError)
                status, headers, body = 0, {}, "No answer from Log Analytics: " + str(reason)
            if status == 204: return None
            if status == 200:
                try: return json.loads(body)
                except ValueError: raise Stop("Log Analytics returned an answer that couldn't be read.") from None
            if status == 401 and refused is None: refused = token; continue
            if status in (0, 429, 500, 502, 503) and attempt < RETRIES and (self.retry_timeouts or not late):
                try: wait = float((headers or {}).get("Retry-After") or 0)
                except ValueError: wait = 0
                wait = min(max(wait, 5 * (attempt + 1)), 60)
                if status == 429: self.pace.pause(wait)
                else: self.cancel.wait(wait)
                continue
            break
        raise runner.failure(body or f"Log Analytics answered with HTTP {status}.")
