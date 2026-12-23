"""Log sources audit: which log tables one client's workspace has received data in over the last week (from its
Usage table), how many Windows and Linux machines are online on the Azure Monitor Agent, and how many of the
Windows ones send no Windows Security Events.

With them, the workspace's data connectors (connectors).

Read-only. One query for the tables, through the Log Analytics query API with the app's Azure CLI session, against the
workspace named in the client's library target file: Lighthouse reaches every delegated workspace from the
managing tenant, so nothing switches the session's subscription."""
import csv
import json
import uuid
from pathlib import Path

from . import connectors
from .audit_evidence import LOGS, csv_value
from .auth_recovery import AuthenticationRequired
from .desktop_backend import Stop, guid, require
from .query_runner import QueryFailed, TIMED_OUT, failure, iso_duration, read_result

DAYS = 7          # How far back the table list reaches.
MAX_ROWS = 5000   # More tables than any workspace has; a longer answer is refused rather than cut short.
TIMEOUT = 120     # Seconds to wait for Log Analytics.
GOVERNMENT = "The Audit tab reads Azure public cloud workspaces only."
# One answer per workspace, one row per finding (Kind): a table with data (from Usage, which records every data
# type, billable or not, hour by hour), the agents online by OS type, and the Windows agents not sending Security
# Events. Missing Heartbeat or SecurityEvent tables count as none (isfuzzy), as in Silent Log Source Detection.
QUERY = f"""let NoHosts = datatable(Computer: string, OSType: string)[];
let NoSenders = datatable(Computer: string)[];
let Online = union isfuzzy=true NoHosts,
        (Heartbeat | where TimeGenerated > ago(1h) and Category == "Azure Monitor Agent" | project Computer, OSType)
    | summarize by Computer, OSType;
let Sending = union isfuzzy=true NoSenders,
        (SecurityEvent | where TimeGenerated > ago(2d) | project Computer)
    | summarize by Computer;
union
    (Usage
     | where TimeGenerated > ago({DAYS}d)
     | summarize LastSeen = max(TimeGenerated), MB = sum(Quantity) by Name = DataType
     | extend Kind = "table", Hosts = long(null)),
    (Online | summarize Hosts = count() by Name = OSType | extend Kind = "agents", LastSeen = datetime(null), MB = real(null)),
    (Online | where OSType == "Windows" | join kind=leftanti Sending on Computer
     | summarize Hosts = count() | extend Name = "Windows", Kind = "not_sending", LastSeen = datetime(null), MB = real(null))
| project Kind, Name, LastSeen, MB, Hosts"""
COLUMNS = ["Kind", "Name", "LastSeen", "MB", "Hosts"]


def number(text, kind=float):
    try: return kind(float(text)) if str(text).strip() else 0
    except ValueError: return 0


def parse(columns, rows):
    """dict(tables=[dict(name, last_seen, mb)], windows, linux, not_sending) from the query's rows (cell text).
    Tables are largest first; last_seen is the Usage hour, ISO text in UTC."""
    require(list(columns) == COLUMNS, "Log Analytics returned columns this audit doesn't know.")
    tables, agents, not_sending = [], {}, 0
    for kind, name, last_seen, mb, hosts in rows:
        if kind == "table" and name:
            tables.append(dict(name=name, last_seen=last_seen, mb=round(number(mb), 3)))
        elif kind == "agents":
            agents[name.casefold()] = agents.get(name.casefold(), 0) + number(hosts, int)
        elif kind == "not_sending":
            not_sending = number(hosts, int)
    tables.sort(key=lambda table: (-table["mb"], table["name"].casefold()))
    return dict(tables=tables, windows=agents.get("windows", 0), linux=agents.get("linux", 0), not_sending=not_sending)


def read_sources(session, target, timeout=TIMEOUT):
    """The log sources of library ``target``'s workspace (see parse), read now, and its ``connectors`` (connectors.read), or
    in ``connectors_problem`` why they couldn't be read: the tables are worth having without them. Raises Stop when the target file
    has no workspace ID or the session isn't in Azure public cloud, QueryFailed when Log Analytics doesn't run the
    query, and AuthenticationRequired when Microsoft wants a fresh sign-in."""
    require(session is not None, "Sign in on Connect first.")
    azure = (target.get("raw") or {}).get("azure") or {}
    workspace_id = guid(str(azure.get("workspace_id") or ""), "workspace ID")
    require((session.az("cloud", "show") or {}).get("name") == "AzureCloud", GOVERNMENT)
    url = LOGS + "/v1/workspaces/" + workspace_id + "/query"
    # The query goes in a request body file: KQL's quotes and pipes never pass through a command line.
    body = Path(session.folder) / ("log-sources-" + uuid.uuid4().hex + ".json")
    body.write_text(json.dumps({"query": QUERY, "timespan": iso_duration(DAYS * 86400)}), encoding="ascii")
    try:
        response = session.az("rest", "--method", "post", "--url", url, "--body", "@" + str(body),
                              "--resource", LOGS, timeout=timeout)
    except AuthenticationRequired:
        raise
    except Stop as error:
        if str(error).startswith("The operation timed out"):  # Session.execute's own timeout.
            raise QueryFailed(TIMED_OUT, f"No answer from Log Analytics after {timeout} seconds.", str(error)) from None
        raise failure(error) from None
    finally:
        try: body.unlink()
        except OSError: pass
    columns, rows, more, partial = read_result(response, MAX_ROWS)
    require(not more, "The workspace returned more tables than this audit lists.")
    result = parse(columns, rows)
    result.update(target=target["target"], client=target.get("name") or "", workspace=azure.get("workspace_name") or "",
                  partial=partial, connectors=[], connectors_problem="")
    try: result["connectors"] = connectors.read(session, target, result["tables"], DAYS)
    except (RuntimeError, OSError, ValueError) as error:
        result["connectors_problem"] = (str(error).strip().splitlines() or [type(error).__name__])[0]
    for table in result["tables"]:
        table["connectors"] = [row["name"] for row in result["connectors"] if table["name"].casefold() in map(str.casefold, row["tables"])]
    return result


def write_csv(path, result):
    """One row per table: the client, the table, its last hour with data (UTC) and its volume in MB."""
    with open(path, "w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("Client target", "Client", "Table", "Last data (UTC)", "MB in the last 7 days", "Connectors"))
        for table in result["tables"]:
            writer.writerow([csv_value(value) for value in (result["target"], result["client"], table["name"], table["last_seen"],
                                                            table["mb"], "; ".join(table.get("connectors", ())))])


def write_connectors_csv(path, result):
    """One row per data connector: whether its data arrives, and which of its data types do."""
    with open(path, "w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("Client target", "Client", "Connector", "Publisher", "Status", "Last data (UTC)", "Receiving", "No data in 7 days", "Not sure"))
        for row in result["connectors"]:
            writer.writerow([csv_value(value) for value in (result["target"], result["client"], row["name"], row["publisher"], row["status"],
                             row["last"], *("; ".join(row[kind]) for kind in ("receiving", "silent", "unsure")))])
