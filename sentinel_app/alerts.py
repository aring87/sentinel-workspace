"""Every client's alerts in one list, grouped by title: which clients have each one, and the accounts, addresses,
domains and files it names, ready to fill in a hunt (hunts). Read-only: one query for each client."""
import json
import re
from datetime import datetime

from . import hunts

LIMIT = 1000        # Titles read from one client. ROW_LIMITS has it.
SEVERITIES = ("Info", "Low", "Medium", "High")  # By the number QUERY gives them.
TABLE = "SecurityAlert"
# Each alert once, at its latest state. What it names is joined on, so an alert that names nothing stays in the list.
QUERY = """let Latest = materialize(SecurityAlert
| summarize arg_max(TimeGenerated, AlertName, DisplayName, AlertSeverity, ProductName, Entities, ExtendedProperties) by SystemAlertId
| extend Title = iff(isempty(AlertName), DisplayName, AlertName),
    Rule = tolower(extract(@"Analytic Rule Ids[^0-9a-zA-Z]+([0-9a-fA-F-]{36})", 1, tostring(ExtendedProperties))));
Latest
| summarize Alerts = count(), FirstSeen = min(TimeGenerated), LastSeen = max(TimeGenerated),
    Severity = max(case(AlertSeverity =~ "High", 3, AlertSeverity =~ "Medium", 2, AlertSeverity =~ "Low", 1, 0)),
    Products = make_set(ProductName, 5), Rules = make_set_if(Rule, isnotempty(Rule), 20) by Title
| join kind=leftouter (
    Latest
    | mv-expand Entity = parse_json(Entities)
    | extend Kind = tolower(tostring(Entity.Type)), Name = tostring(Entity.Name), Suffix = tostring(Entity.UPNSuffix)
    | extend Value = case(
        Kind == "account", iff(isempty(Suffix) or Name contains "@", Name, strcat(Name, "@", Suffix)),
        Kind == "mailbox", tostring(Entity.MailboxPrimaryAddress),
        Kind == "ip", tostring(Entity.Address),
        Kind == "url", tostring(Entity.Url),
        Kind == "dns", tostring(Entity.DomainName),
        Kind == "filehash", tostring(Entity.Value),
        "")
    | where isnotempty(Value)
    | summarize Accounts = make_set_if(Value, Kind in ("account", "mailbox"), 200), Addresses = make_set_if(Value, Kind == "ip", 200),
        Domains = make_set_if(Value, Kind in ("url", "dns"), 200), Hashes = make_set_if(Value, Kind == "filehash", 200) by Title
  ) on Title
| project Title, Alerts, FirstSeen, LastSeen, Severity, Products, Rules, Accounts, Addresses, Domains, Hashes
| sort by Alerts desc"""
NAMED = dict(user="Accounts", ip="Addresses", domain="Domains", hash="Hashes")  # A hunt input's type -> the column for it.


def job():
    """The query as a hunt's: hunts.run then tells a client without alerts from one that sends none."""
    return dict(name="Alerts", description="", techniques=[], tables=[TABLE], query=QUERY, uses=[], text=QUERY)


def read(session, clients, seconds, cancel=None, progress=None):
    """{target: outcome} for every one of ``clients``. ``progress(target, outcome)`` is hunts.run's."""
    told = progress and (lambda number, target, result: progress(target, result))
    return {target: result for (_, target), result in hunts.run(session, clients, [job()], seconds, LIMIT, cancel, told).items()}


def _list(value):
    """A dynamic column's values: Log Analytics sends them as JSON text."""
    if isinstance(value, str):
        try: value = json.loads(value)
        except ValueError: return []
    return [str(item) for item in value if item not in (None, "")] if isinstance(value, list) else []


def moment(value):
    """A time from Log Analytics on this PC's clock, or None."""
    try: return datetime.fromisoformat(str(value)).astimezone()
    except ValueError: return None


def group(results):
    """One dict for each alert title: title, severity (a number), alerts, first, last, products, clients {target: how many
    alerts}, rules {ID of a Sentinel rule that raised it: the targets it did so at} and, for each of NAMED's types, the values a hunt can take. ``unnamed`` are accounts it can't: those given
    without a full sign-in name. The titles at most clients come first."""
    found = {}
    for target, result in results.items():
        if not isinstance(result, dict): continue
        for values in result["rows"]:
            row = dict(zip(result["columns"], values)); title = str(row.get("Title") or "").strip() or "(no title)"
            alert = found.setdefault(title.casefold(), dict(title=title, severity=0, alerts=0, first=None, last=None, products=[],
                                                            clients={}, rules={}, unnamed=[], **{kind: [] for kind in NAMED}))
            count = int(row.get("Alerts") or 0)
            alert["alerts"] += count; alert["clients"][target] = alert["clients"].get(target, 0) + count
            for rule_id in _list(row.get("Rules")): alert["rules"].setdefault(rule_id.lower(), []).append(target)
            alert["severity"] = max(alert["severity"], min(int(row.get("Severity") or 0), len(SEVERITIES) - 1))
            for key, column, pick in (("first", "FirstSeen", min), ("last", "LastSeen", max)):
                times = [time for time in (alert[key], moment(row.get(column))) if time is not None]
                alert[key] = pick(times) if times else None
            alert["products"] += [name for name in _list(row.get("Products")) if name not in alert["products"]]
            for kind, column in NAMED.items():
                for text in _list(row.get(column)):
                    value = hunts.clean(kind, text)
                    if value is None:
                        if kind == "user" and text not in alert["unnamed"]: alert["unnamed"].append(text)
                        continue
                    value = value.lower() if kind == "user" else value
                    if value not in alert[kind]: alert[kind].append(value)
    return sorted(found.values(), key=lambda alert: (-len(alert["clients"]), -alert["severity"], -alert["alerts"], alert["title"].casefold()))


def fill(hunt, alert):
    """{input: text} for what ``alert`` can fill in of ``hunt``: accounts, addresses, domains and hashes by the input's
    type, and the title in an input named alert. An input for one value is filled only when the alert names just one."""
    typed = {}
    for key, spec in hunt["inputs"].items():
        kind, many = spec["type"].removesuffix("_list"), spec["type"].endswith("_list")
        values = [alert["title"]] if kind == "text" and key == "alert" else alert.get(kind, []) if kind in NAMED else []
        if many: typed[key] = ", ".join(values[:hunts.MAX_VALUES])
        elif len(values) == 1: typed[key] = values[0]
    return {key: text for key, text in typed.items() if text}


def copies(alert, ticked):
    """[(rule ID, targets)] of the Sentinel rules behind ``alert``, the one at most clients first. Clients with a rule of
    their own each have another ID. Only those at the ``ticked`` clients count, when any of them has one."""
    found = {rule_id: [target for target in targets if target in ticked] for rule_id, targets in alert["rules"].items()}
    found = {rule_id: targets for rule_id, targets in found.items() if targets} or alert["rules"]
    most = lambda targets: sorted(targets, key=lambda target: (-alert["clients"].get(target, 0), target.casefold()))
    return sorted(((rule_id, most(targets)) for rule_id, targets in found.items()),
                  key=lambda item: (-len(item[1]), -sum(alert["clients"].get(target, 0) for target in item[1]), item[0]))


def suggest(found, alert):
    """The one of ``found`` (hunts) made for an alert with this title, by the words its file lists, or None. Each is the
    start of a word in the title; one in capitals (MFA) is the whole word."""
    def has(word): return re.search(r"(?<!\w)" + re.escape(word) + (r"(?!\w)" if word.isupper() else ""), alert["title"], re.I)
    scores = [(sum(bool(has(word)) for word in hunt["alerts"]), hunt) for hunt in found]
    best = max((score for score, _ in scores), default=0)
    return next(hunt for score, hunt in scores if score == best) if best else None
