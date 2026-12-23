"""Hunts: a saved set of KQL queries run together on every client, such as everything to look at when many clients
raise the same alert. Read-only: each query goes to Log Analytics through log_analytics, like Query clients' own.

A hunt is one YAML file (docs/HUNTS.md): those that come with the app are in hunts/, the analyst's own in
desktop-data/hunts. What the analyst fills in (an alert name, addresses) reaches a query only as a quoted let value,
never as KQL.

"No rows" means a client is clean only if the client sends the data. So wherever a query finds nothing, the workspace's
Usage table is read once for the tables that received data, and the answer says "No data" or "not sure" where that is
the truth."""
import csv
import ipaddress
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timezone
from pathlib import Path

from . import client_query as fleet
from . import kql_check, kql_parser
from .audit_evidence import csv_value
from .desktop_backend import Stop, require
from .query_runner import read_result
from .repository_catalog import CatalogError, parse_yaml

HOUR, DAY = 3600, 86400
LOOKBACKS = {"1h": HOUR, "4h": 4 * HOUR, "24h": DAY, "1d": DAY, "3d": 3 * DAY, "7d": 7 * DAY, "14d": 14 * DAY,
             "30d": 30 * DAY, "90d": 90 * DAY}  # The ranges Query clients offers.
TYPES = ("text", "user", "ip", "domain", "hash")  # Each also as a list: ip_list.
MAX_VALUES = 1000    # In one list.
MAX_QUERIES = 50     # In one hunt.
MAX_TABLES = 5000    # Rows of the Usage check: more tables than any workspace has.
# Logs such as sign-ins arrive all day, so none in the time range means that the client isn't sending them. These tables
# get a row only when something is raised: a quiet day is an answer, and only a long silence says nothing is connected.
QUIET_TABLES, QUIET_DAYS = ("SecurityAlert", "SecurityIncident"), 30

# What one query came to at one client. HITS to NO_DATA are answers; the rest are fleet's own reasons for none.
HITS, CLEAN, UNSURE, NO_DATA = "hits", "clean", "unsure", "no data"
SEMANTIC = "Test query semantic error"
CLIENT_WIDE = ("Test query access denied", "Test query workspace not found", fleet.SIGN_IN)  # The same for every query.


class HuntError(ValueError):
    """A hunt file that can't be used, in words for whoever wrote it."""


class InputError(ValueError):
    """A value the analyst has to put right; ``key`` is its input."""

    def __init__(self, key, message):
        super().__init__(message)
        self.key = key


# ---------------------------------------------------------------- files
def _text(data, field, where, required=False):
    value = data.get(field)
    if value is None and not required: return ""
    if not isinstance(value, str) or not value.strip(): raise HuntError(f"{where} needs {field}, as text.")
    return value.strip()


def _names(data, field, where, required=False, example="T1078"):
    value = data.get(field)
    if value is None and not required: return []
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value) or \
            required and not value:
        raise HuntError(f"{where} needs {field}, as a list: [{'SigninLogs' if field == 'tables' else example}].")
    return [item.strip() for item in value]


def _known(data, fields, where):
    if not isinstance(data, dict): raise HuntError(f"{where} isn't a set of fields.")
    extra = sorted(set(data) - set(fields))
    if extra: raise HuntError(f"{where} has a field this app doesn't know: {', '.join(extra)}.")


def words(query):
    """The names a query uses, leaving out text in quotes, comments and what follows a dot."""
    found = kql_check.tokens(query)
    return {token.text for index, token in enumerate(found)
            if token.kind == "word" and not (index and found[index - 1].text == ".")}


def parse(raw, path="", shipped=False):
    """The hunt in a file's bytes: dict(name, description, seconds, inputs, queries, path, shipped). Raises HuntError."""
    try: data = parse_yaml(raw)
    except CatalogError as error: raise HuntError(str(error)) from None
    _known(data, ("name", "description", "lookback", "alerts", "inputs", "queries"), "The hunt")
    hunt = dict(name=_text(data, "name", "The hunt", True), description=_text(data, "description", "The hunt"),
                alerts=_names(data, "alerts", "The hunt", example="inbox rule"), inputs={}, queries=[], path=str(path), shipped=shipped)
    lookback = str(data.get("lookback", "7d"))
    if lookback not in LOOKBACKS: raise HuntError("lookback must be one of " + ", ".join(LOOKBACKS) + ".")
    hunt["seconds"] = LOOKBACKS[lookback]
    inputs = data.get("inputs") or {}
    if not isinstance(inputs, dict): raise HuntError("inputs must be a set of names.")
    for key, spec in inputs.items():
        where = f"Input {key}"
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", key) or key in kql_check.KEYWORDS | kql_check.FUNCTIONS | \
                kql_check.OPERATORS | kql_check.WORD_OPERATORS | kql_check.AGGREGATES:
            raise HuntError(f"{where}: use a name in small letters that KQL doesn't use itself.")
        _known(spec, ("label", "type", "required", "hint"), where)
        kind = spec.get("type", "text")
        if kind not in TYPES and kind not in [name + "_list" for name in TYPES]:
            raise HuntError(f"{where}: type must be one of {', '.join(TYPES)}, or one of them with _list.")
        if type(spec.get("required", False)) is not bool: raise HuntError(f"{where}: required must be true or false.")
        hunt["inputs"][key] = dict(label=_text(spec, "label", where) or key, type=kind, hint=_text(spec, "hint", where),
                                   required=spec.get("required", False))
    queries = data.get("queries")
    if not isinstance(queries, list) or not 1 <= len(queries) <= MAX_QUERIES:
        raise HuntError(f"The hunt needs queries: 1 to {MAX_QUERIES} of them.")
    for number, item in enumerate(queries, 1):
        where = f"Query {number}"
        _known(item, ("name", "description", "techniques", "tables", "always", "query"), where)
        query = dict(name=_text(item, "name", where, True), description=_text(item, "description", where),
                     techniques=_names(item, "techniques", where), tables=_names(item, "tables", where, True),
                     always=item.get("always", False), query=_text(item, "query", where, True))
        if type(query["always"]) is not bool: raise HuntError(f"{where}: always must be true or false.")
        if query["name"].casefold() in {other["name"].casefold() for other in hunt["queries"]}:
            raise HuntError(f"Two queries are named {query['name']}.")
        try: fleet.prepared(query["query"], 1)
        except Stop as error: raise HuntError(f"{where}: {error}") from None
        used = words(query["query"])
        query["uses"] = [key for key in hunt["inputs"] if key in used]
        hunt["queries"].append(query)
    unused = [key for key in hunt["inputs"] if not any(key in query["uses"] for query in hunt["queries"])]
    if unused: raise HuntError("No query uses the input " + ", ".join(unused) + ".")
    return hunt


def load(shipped, own):
    """(hunts, problems): every hunt in the two folders by name, and (file name, why) for each that can't be used."""
    hunts, problems = [], []
    for folder, comes_with_app in ((Path(shipped), True), (Path(own), False)):
        for path in sorted(folder.glob("*.y*ml")) if folder.is_dir() else ():
            try: hunts.append(parse(path.read_bytes(), path, comes_with_app))
            except (HuntError, OSError) as error: problems.append((path.name, str(error)))
    names = [hunt["name"] for hunt in hunts]
    for hunt in hunts:  # The analyst's changed copy of one that comes with the app is told apart.
        hunt["title"] = hunt["name"] + (" (mine)" if names.count(hunt["name"]) > 1 and not hunt["shipped"] else "")
    return sorted(hunts, key=lambda hunt: (hunt["title"].casefold(), hunt["path"])), problems


# ---------------------------------------------------------------- inputs
DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}")
WORDS = dict(ip="an IP address", domain="a domain", hash="an MD5, SHA1 or SHA256 hash", user="a sign-in name like user@company.com",
             text="text")


def clean(kind, value):
    """One value as the logs write it, or None when it isn't a ``kind``. Reports write addresses so that they can't be
    clicked (1.2.3[.]4, hxxps://…); those are read as meant."""
    value = value.strip()
    if any(ord(letter) < 32 for letter in value): return None
    if kind == "text": return value
    if kind in ("ip", "domain"):
        value = re.sub(r"\[\.\]|\(\.\)|\[dot\]", ".", value, flags=re.I).replace("[:]", ":")
    if kind == "ip":
        try: return str(ipaddress.ip_address(value))
        except ValueError: return None
    if kind == "domain":
        value = re.split(r"[/?#:]", re.sub(r"^[a-z]+:/*", "", value.lower()))[0].strip(".")
        return value if DOMAIN.fullmatch(value) else None
    if kind == "hash":
        value = value.lower()
        return value if re.fullmatch(r"[0-9a-f]+", value) and len(value) in (32, 40, 64) else None
    return value if re.fullmatch(r"[^\s@\"']+@[^\s@\"']+", value) else None


def read_input(key, spec, text):
    """What the analyst typed as the value the queries get: text, or a list without repeats. Raises InputError."""
    kind, many = spec["type"].removesuffix("_list"), spec["type"].endswith("_list")
    parts = re.split(r"[,;\r\n]+" if kind == "text" else r"[\s,;]+", text) if many else [text]
    parts = [part.strip() for part in parts if part.strip()]
    if not parts and spec["required"]: raise InputError(key, f"Fill in {spec['label']}.")
    values = []
    for part in parts:
        value = clean(kind, part)
        if value is None:
            shown = part if len(part) <= 60 else part[:59] + "…"
            raise InputError(key, f"{spec['label']}: “{shown}” isn't {WORDS[kind]}."
                             + (" Ranges can't be searched; list the addresses." if kind == "ip" and "/" in part else ""))
        if value not in values: values.append(value)
    if len(values) > MAX_VALUES: raise InputError(key, f"{spec['label']}: at most {MAX_VALUES:,} at a time.")
    return values if many else (values or [""])[0]


def let(key, value):
    """``value`` as a KQL let statement. JSON's quoting is KQL's own for text and for dynamic()."""
    quoted = json.dumps(value, ensure_ascii=False)
    return f"let {key} = " + (f"dynamic({quoted})" if isinstance(value, list) else quoted) + ";"


def fill(hunt, typed):
    """(jobs, left out, values) for what the analyst ``typed`` in each input. A job is one of the hunt's queries with
    its ``text`` ready to run. A query whose inputs are all empty has nothing to look for, so it is left out, unless its
    file says it is ``always`` run."""
    values = {key: read_input(key, spec, typed.get(key, "")) for key, spec in hunt["inputs"].items()}
    jobs, left_out = [], []
    for query in hunt["queries"]:
        if query["uses"] and not query["always"] and not any(values[key] for key in query["uses"]): left_out.append(query); continue
        # On the query's own first line, so the line numbers in Log Analytics' messages stay those of the file.
        lets = " ".join(let(key, values[key]) for key in query["uses"])
        jobs.append(dict(query, text=(lets + " " if lets else "") + query["query"]))
    if not jobs:
        raise InputError(next(iter(hunt["inputs"])), "Fill in at least one of: "
                         + ", ".join(spec["label"] for spec in hunt["inputs"].values()) + ".")
    return jobs, left_out, values


# ---------------------------------------------------------------- running
def usage_query(seconds):
    quiet = ", ".join(f'"{table}"' for table in QUIET_TABLES)
    return (f"Usage\n| where TimeGenerated >= ago({seconds}s) or DataType in ({quiet})\n"
            f"| summarize MB = sum(Quantity) by DataType\n| take {MAX_TABLES}")


def silence(tables):
    """How long ``tables`` have sent nothing, for a message: all of them quiet ones, or not."""
    return f"in the last {QUIET_DAYS} days" if set(tables) <= set(QUIET_TABLES) else "in the time range"


def tables_with_data(logs, client, seconds):
    """The tables that received data at ``client`` in the time range, or for QUIET_TABLES in the last QUIET_DAYS, in
    small letters. Usage is written by the hour, so at least a day is read."""
    recent = max(int(seconds), DAY)
    answer = logs.query(client["workspace_id"], usage_query(recent), fleet.iso_duration(max(recent, QUIET_DAYS * DAY)))
    if answer is None: return set()
    columns, rows, _, partial = read_result(answer, MAX_TABLES)
    require("DataType" in columns and not partial, "Log Analytics returned only part of the Usage table.")
    return {row[columns.index("DataType")].lower() for row in rows}


def missing_table(job, result):
    """The hunt table Log Analytics says the workspace doesn't have, or None: a misspelt column is a fault in the
    query, not missing data."""
    if result["problem"] != SEMANTIC: return None
    named = {name.lower() for name in re.findall(r"named '([^']+)'|table '([^']+)'", result["raw"]) for name in name if name}
    return next((table for table in job["tables"] if table.lower() in named), None)


def judge(job, result, present):
    """``result`` (one of fleet's outcomes) with its ``kind``: whether finding nothing means anything there. ``present``
    are the tables with data, or None when that couldn't be read."""
    absent = missing_table(job, result)
    if absent is None and result["problem"] == SEMANTIC and present is not None:  # Said some other way.
        absent = next(iter(job["tables"]), None) if not present & {table.lower() for table in job["tables"]} else None
    if result["status"] != fleet.OK and absent is None: return dict(result, kind=result["status"])
    if result["rows"]: return dict(result, kind=HITS)
    empty = [table for table in job["tables"] if table == absent or present is not None and table.lower() not in present]
    others = [table for table in job["tables"] if table not in empty]
    if absent and others:  # The query stopped at the missing table, so the others went unread.
        return dict(result, kind=fleet.FAILED)
    named = " or ".join(empty)
    if empty and not others:
        return dict(result, status=fleet.OK, kind=NO_DATA, label="No data in " + named, message=(
            f"This client sent nothing to {named} {silence(empty)}, so the query can't tell whether it is affected. "
            "Check the client's data connectors."))
    if empty:
        return dict(result, kind=UNSURE, label=f"No rows, but no data in {named}", message=(
            f"Nothing was found in {' or '.join(others)}, but this client sent nothing to {named} {silence(empty)}."))
    if present is None:
        return dict(result, kind=UNSURE, label="No rows, data not checked", message=(
            "Nothing was found, but the app couldn't read which tables this client sends data to."))
    if result["partial"]:
        return dict(result, kind=UNSURE, message="Log Analytics returned only part of the answer: " + result["partial"])
    return dict(result, kind=CLEAN)


def check_queries(jobs):
    """Read every query with Microsoft's parser before any client is asked. Raises Stop naming the one at fault."""
    for job in jobs:
        errors = kql_parser.check(job["text"]).errors
        if errors: raise Stop(f"The query “{job['name']}” can't run. {errors[0]}")


def run(session, clients, jobs, seconds, limit, cancel=None, progress=None, workers=fleet.WORKERS):
    """Run every one of ``jobs`` on every one of ``clients`` (roster rows) and return {(job number, target): outcome},
    each outcome with its ``kind``. One query goes to all the clients before the next starts, so the first answers show
    who is affected. ``progress(job number, target, outcome)`` is called from the worker threads, as fleet.run's is.

    A client that refuses the first query isn't asked the others, and a query Log Analytics can't read anywhere isn't
    sent to every client. Setting ``cancel`` stops the rest and keeps the answers already in."""
    require(session is not None, "Sign in on Connect first.")
    require(limit in fleet.ROW_LIMITS, "Choose one of the row limits.")
    check_queries(jobs)
    texts = [fleet.prepared(job["text"], limit) for job in jobs]
    cancel, progress = cancel or threading.Event(), progress or (lambda number, target, result: None)
    skipped, asked = fleet.split(clients)
    results = {(number, target): dict(result, kind=fleet.SKIPPED) for target, result in skipped.items()
               for number in range(len(jobs))}
    logs = fleet.service(session, cancel)
    if asked and not cancel.is_set(): fleet.ready(session, logs)
    refused, broken = {}, {}  # Target -> its outcome for every query; job number -> the outcome at every client.
    present, locks = {}, {client["target"]: threading.Lock() for client in asked}

    def data_at(client):
        """Read once for each client, and only for those where a query found nothing."""
        with locks[client["target"]]:
            if client["target"] not in present:
                try: found = tables_with_data(logs, client, seconds)
                except Exception: found = None  # Said as "data not checked".
                present[client["target"]] = found
            return present[client["target"]]

    def one(pair):
        (number, job), client = pair
        target = client["target"]
        if cancel.is_set(): result = fleet.outcome(client, fleet.CANCELLED, "Cancelled", "Cancelled before its query was sent.")
        elif target in refused: result = refused[target]
        elif number in broken: result = dict(broken[number], client=client)
        else:
            progress(number, target, None)
            result = fleet.query_client(logs, client, texts[number], seconds, limit)
            if result["problem"] in CLIENT_WIDE: refused[target] = result
            elif result["problem"] == "Test query syntax error": broken[number] = result
        nothing = result["status"] == fleet.OK and not result["rows"] or result["problem"] == SEMANTIC
        result = judge(job, result, data_at(client) if nothing and not cancel.is_set() else None)
        progress(number, target, result)
        return (number, target), result

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results.update(pool.map(one, [(job, client) for job in enumerate(jobs) for client in asked]))
    return results


# ---------------------------------------------------------------- results
def cell(result):
    """(text, tone) for one square of the results grid. ``result`` may also be None (not asked yet) or 'Running…'."""
    if result is None: return "", "neutral"
    if isinstance(result, str): return result, "neutral"
    kind = result["kind"]
    if kind == HITS: return f"{len(result['rows']):,}" + ("+" if result["more"] else ""), "danger"
    if kind == CLEAN: return "0", "success"
    if kind == UNSURE: return "0, not sure", "warning"
    if kind == NO_DATA: return "No data", "warning"
    return result["label"], "neutral" if kind in (fleet.SKIPPED, fleet.CANCELLED) else "error"


def standing(results):
    """What a client's outcomes say together: HITS if any query found something, CLEAN only if every one was sure."""
    kinds = [result["kind"] if isinstance(result, dict) else None for result in results]
    return HITS if HITS in kinds else CLEAN if kinds and set(kinds) == {CLEAN} else UNSURE


def rank(results):
    """Sorts clients: most queries with hits first, then most rows, then those that aren't sure, the clean ones, and
    those that weren't asked."""
    hits = [result for result in results if result["kind"] == HITS]
    last = 2 if all(result["kind"] == fleet.SKIPPED for result in results) else int(standing(results) == CLEAN)
    return -len(hits), -sum(len(result["rows"]) for result in hits), last


def file_name(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:50] or "hunt"


def export(folder, hunt, jobs, left_out, values, clients, results, ran):
    """Save a run in a new folder inside ``folder`` and return it: hunt.txt (what was run, when and with what),
    summary.csv (every client against every query) and one CSV with the rows of each query. ``ran`` is dict(stamp,
    seconds, limit)."""
    base = Path(folder) / f"hunt-{file_name(hunt['name'])}-{ran['stamp']:%Y%m%d-%H%M%S}"
    base.mkdir()
    shown = lambda value: ", ".join(value) if isinstance(value, list) else value
    lines = ["Hunt: " + hunt["name"], "Run: " + ran["stamp"].astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
             "Time range: the " + fleet.iso_duration(ran["seconds"]) + " before the run",
             f"Rows read from each client, at most: {ran['limit']:,}", f"Clients: {len(clients)}"]
    lines += [f"{spec['label']}: {shown(values[key]) or '(empty)'}" for key, spec in hunt["inputs"].items()]
    lines += ["Not run, its inputs were empty: " + query["name"] for query in left_out]
    for number, job in enumerate(jobs, 1):
        lines += ["", f"--- {number}. {job['name']}" + (f" ({', '.join(job['techniques'])})" if job["techniques"] else ""),
                  "Tables: " + ", ".join(job["tables"]), job["text"]]
    (base / "hunt.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    with open(base / "summary.csv", "w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(["Client target", "Client", "Workspace", "Queries with hits"] + [csv_value(job["name"]) for job in jobs])
        for client in clients:
            row = [results[number, client["target"]] for number in range(len(jobs))]
            writer.writerow([csv_value(client[field]) for field in ("target", "client", "workspace")]
                            + [sum(result["kind"] == HITS for result in row)]
                            + [csv_value(("Failed: " if result["kind"] == fleet.FAILED else "") + result["label"]) for result in row])
    for number, job in enumerate(jobs):
        fleet.write_csv(base / f"{number + 1:02d}-{file_name(job['name'])}.csv",
                        [results[number, client["target"]] for client in clients])
    return base
