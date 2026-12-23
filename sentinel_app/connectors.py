"""The data connectors of one client's workspace, and whether each one's logs arrive.

Sentinel keeps, for each connector installed, the data types it brings and the query its own Data connectors page runs for
"last data received"; the same queries are asked here. A connector set up without such a record (from before the content
hub) is listed as set up. Read-only: three lists from Azure Resource Manager, and Log Analytics queries."""
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlsplit

from .audit_evidence import ARM
from .desktop_backend import Stop, require
from .fleet_drift import workspace_of
from .log_analytics import WORKERS, LogAnalytics
from .query_runner import QueryFailed, iso_duration, read_result

VERSION = "2025-09-01"
MAX_PAGES = 50
TIMEOUT = 60  # Seconds for one connector's query.
RECEIVING, SILENT, UNSURE, SET_UP = "Receiving data", "No data", "Not sure", "Set up"
ORDER = (RECEIVING, SILENT, UNSURE, SET_UP)
# "SigninLogs | summarize Time = max(TimeGenerated) | where isnotempty(Time)": the Usage table has answered that already.
PLAIN = re.compile(r"\s*(\w+)\s*\|\s*summarize\s+\w+\s*=\s*max\s*\(\s*TimeGenerated\s*\)\s*(\|\s*where\s+isnotempty\(\s*\w+\s*\)\s*)?;?\s*")
# Some look back 12 hours only; how far is this audit's to say.
RECENT = re.compile(r"\|\s*where\s+TimeGenerated\s*>=?\s*ago\s*\([^()]*\)\s*(?=\|)")
PLACEHOLDER = "{{graphQueriesTableName}}"  # Filled in by the portal from the field of that name.
MOMENT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d")
# What the portal calls the connections that have no record of their own.
KINDS = {"azureactivedirectory": "Microsoft Entra ID Protection", "azuresecuritycenter": "Microsoft Defender for Cloud",
         "azureadvancedthreatprotection": "Microsoft Defender for Identity", "microsoftcloudappsecurity": "Microsoft Defender for Cloud Apps",
         "microsoftdefenderadvancedthreatprotection": "Microsoft Defender for Endpoint", "microsoftthreatprotection": "Microsoft Defender XDR",
         "officeatp": "Microsoft Defender for Office 365", "officeirm": "Microsoft Purview Insider Risk Management", "office365": "Microsoft 365",
         "threatintelligence": "Threat intelligence platforms", "threatintelligencetaxii": "Threat intelligence - TAXII",
         "microsoftthreatintelligence": "Microsoft Defender Threat Intelligence", "amazonwebservicescloudtrail": "Amazon Web Services",
         "amazonwebservicess3": "Amazon Web Services S3", "dynamics365": "Dynamics 365"}


def listed(session, workspace, resource, options=""):
    """Every record of a Sentinel ``resource`` list of the workspace."""
    url = first = (ARM + quote(workspace["resource_id"], safe="/") + "/providers/Microsoft.SecurityInsights/" + resource +
                   "?api-version=" + VERSION + options)
    records = []
    for _ in range(MAX_PAGES):
        here, expected = urlsplit(url), urlsplit(first)
        require((here.scheme, here.netloc, here.path.lower()) == (expected.scheme, expected.netloc, expected.path.lower()),
                "Azure returned a page link outside this workspace's connectors.")
        page = session.az("rest", "--method", "get", "--url", url, "--resource", ARM + "/") or {}
        records += [record for record in page.get("value") or [] if isinstance(record, dict)]
        url = page.get("nextLink")
        if not url: return records
    raise Stop("The workspace returned more connectors than this audit reads.")


def _dict(value): return value if isinstance(value, dict) else {}


def _key(title):
    """A title to compare by: "Okta Single Sign-On (Preview)" is the same connector as without the ending."""
    return " ".join(re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", str(title)).casefold().split())


def installed(templates, definitions, connections):
    """[dict(name, publisher, types {data type: query})], one for each connector, from the three lists."""
    configs = []
    for template in templates:
        properties = _dict(template.get("properties"))
        if "DataConnector" not in str(properties.get("contentKind") or ""): continue
        inside = [_dict(_dict(item).get("properties")).get("connectorUiConfig")
                  for item in _dict(properties.get("mainTemplate")).get("resources") or []]
        configs += [config for config in inside if isinstance(config, dict)] or [dict(title=properties.get("displayName"))]
    configs += [_dict(_dict(record.get("properties")).get("connectorUiConfig")) for record in definitions + connections]
    found, ids = {}, set()
    for config in configs:
        name = str(config.get("title") or "").strip()
        if not name: continue
        entry = found.setdefault(_key(name), dict(name=name, publisher=str(config.get("publisher") or ""), types={}, set_up=False))
        ids.add(str(config.get("id") or "").casefold())
        for item in config.get("dataTypes") or []:
            query = _dict(item).get("lastDataReceivedQuery")
            if not isinstance(query, str) or not query.strip(): continue
            table = str(config.get("graphQueriesTableName") or PLACEHOLDER)
            query = RECENT.sub("", re.sub("[\u200b\ufeff]", "", query.replace(PLACEHOLDER, table)))
            entry["types"].setdefault(str(item.get("name") or "Data").replace(PLACEHOLDER, table), query)
    names = {str(record.get("name") or "").casefold() for record in definitions}
    for record in connections:
        kind, properties = str(record.get("kind") or ""), _dict(record.get("properties"))
        if properties.get("connectorUiConfig") or kind.casefold() in ids or \
                str(properties.get("connectorDefinitionName") or "").casefold() in names - {""}: continue
        name = KINDS.get(kind.casefold()) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", kind)
        if name: found.setdefault(_key(name), dict(name=name, publisher="", types={}, set_up=True))
    return list(found.values())


def source(query):
    """The table or function a data type's query starts from."""
    match = re.match(r"\s*(\w+)", query)
    return match[1] if match else ""


def received(service, workspace_id, query, days):
    """When the data ``query`` looks at last arrived: ISO text, "" for not in ``days``, None when it can't be told."""
    if PLACEHOLDER in query: return None
    try:
        answer = service.query(workspace_id, query, iso_duration(days * 86400), TIMEOUT)
        if answer is None: return ""  # The workspace has no data at all.
        rows = read_result(answer, 10)[1]
    except QueryFailed as error: return "" if error.problem == "Test query semantic error" else None  # No such table here.
    except (RuntimeError, OSError, ValueError): return None
    return max((value for row in rows for value in row if MOMENT.match(value)), default="")


def read(session, target, tables, days):
    """[dict(name, publisher, status, last, receiving, silent, unsure, tables)] for library-like ``target``, those that
    receive data first. ``tables`` are log_sources', with data in the last ``days``."""
    workspace = workspace_of(target)
    require(workspace, "The client's file doesn't name its subscription, resource group and workspace, which the connector list needs.")
    lists = (("contentTemplates", "&$filter=" + quote("properties/contentKind eq 'DataConnector'", safe="") +
              "&$expand=" + quote("properties/mainTemplate", safe="")), ("dataConnectorDefinitions", ""), ("dataConnectors", ""))
    with ThreadPoolExecutor(len(lists)) as pool:
        found = installed(*pool.map(lambda item: listed(session, workspace, *item), lists))
    seen = {table["name"].casefold(): table["last_seen"] for table in tables}
    answers, ask = {}, []
    for query in dict.fromkeys(query for connector in found for query in connector["types"].values()):
        plain = PLAIN.fullmatch(query)
        if plain: answers[query] = seen.get(plain[1].casefold(), "")
        else: ask.append(query)
    if ask:
        service = LogAnalytics(session)
        with ThreadPoolExecutor(WORKERS) as pool:
            answers.update(zip(ask, pool.map(lambda query: received(service, workspace["workspace_id"], query, days), ask)))
    return sorted((judged(connector, answers) for connector in found), key=lambda row: (ORDER.index(row["status"]), row["name"].casefold()))


def judged(connector, answers):
    types = connector["types"]
    receiving = [name for name, query in types.items() if answers[query]]
    unsure = [name for name, query in types.items() if answers[query] is None]
    status = RECEIVING if receiving else UNSURE if unsure or not types and not connector["set_up"] else SILENT if types else SET_UP
    return dict(name=connector["name"], publisher=connector["publisher"], status=status, receiving=receiving, unsure=unsure,
                silent=[name for name, query in types.items() if answers[query] == ""],
                last=max((answers[types[name]] for name in receiving), default=""),
                tables=sorted({source(types[name]) for name in receiving}))
