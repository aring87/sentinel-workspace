"""The data connectors of a client's workspace, from recorded Azure answers. Nothing is asked of Azure."""
import json
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote

from sentinel_app import connectors, log_analytics
from sentinel_app.desktop_backend import Stop

TARGET = dict(target="acme", raw=dict(azure=dict(subscription_id="s", resource_group="rg", workspace_name="law", tenant_id="t",
                                                 workspace_id="11111111-1111-4111-8111-111111111111")))
plain = lambda table: f"{table}\n            | summarize Time = max(TimeGenerated)\n            | where isnotempty(Time)"
PALO = 'CommonSecurityLog | where DeviceVendor == "Palo Alto Networks" | summarize Time = max(TimeGenerated) | where isnotempty(Time)'
MISSING = json.dumps(dict(error=dict(message="x", code="BadArgumentError", innererror=dict(
    code="SemanticError", message="'where' operator: Failed to resolve table or column expression named 'Okta_CL'"))))


def config(title, types, **more): return dict(more, title=title, dataTypes=[dict(name=name, lastDataReceivedQuery=query) for name, query in types.items()])
def template(ui=None, name="", kind="DataConnector"):
    resources = [dict(type="x/dataConnectors", properties=dict(connectorUiConfig=ui))] if ui else []
    return dict(properties=dict(contentKind=kind, displayName=name, mainTemplate=dict(resources=resources)))


class Azure:
    def __init__(self, **lists): self.lists, self.urls, self.sent = lists, [], []
    def az(self, *args, **options):
        if args[0] == "account": return dict(accessToken="token")
        url = unquote(args[args.index("--url") + 1]); self.urls.append(url)
        assert args[:3] == ("rest", "--method", "get"), args
        answer = self.lists.get(url.split("Microsoft.SecurityInsights/")[1].split("?")[0], [])
        if isinstance(answer, Exception): raise answer
        return answer if isinstance(answer, dict) else dict(value=answer)
    def send(self, url, token, payload, timeout):
        self.sent.append(payload)
        if "Okta_CL" in payload["query"]: return 400, {}, MISSING
        if "Broken" in payload["query"]: return 403, {}, "{}"
        rows = [["2026-12-02T10:00:00Z"]] if "Palo" in payload["query"] else []
        return 200, {}, json.dumps(dict(tables=[dict(name="PrimaryResult", columns=[dict(name="Time")], rows=rows)]))


class ConnectorTests(unittest.TestCase):
    def read(self, tables=(), **lists):
        self.azure = Azure(**lists)
        with patch.object(log_analytics.LogAnalytics.__init__, "__defaults__", (None, None, self.azure.send)):
            return {row["name"]: row for row in connectors.read(self.azure, TARGET, [dict(name=name, last_seen=last) for name, last in tables], 7)}

    def test_each_connector_says_which_of_its_data_arrives(self):
        found = self.read([("SigninLogs", "2026-12-01T16:00:00Z"), ("CommonSecurityLog", "2026-12-02T10:00:00Z")], contentTemplates=[
            template(config("Microsoft Entra ID", dict(SigninLogs=plain("SigninLogs"), AuditLogs=plain("AuditLogs")), publisher="Microsoft")),
            template(config("Palo Alto", {"CommonSecurityLog (PaloAlto)": PALO})),
            template(config("Fortinet", {"CommonSecurityLog (Fortinet)": PALO.replace("Palo Alto Networks", "Fortinet")})),
            template(config("Okta", dict(Okta_CL='Okta_CL | where x == "y" | summarize max(TimeGenerated)'))),
            template(config("Odd", dict(Broken="Broken | where 1 == 1 | summarize max(TimeGenerated)"))),
            template(name="Nothing inside"), template(config("A rule", {}), kind="AnalyticsRule")])
        self.assertEqual({name: row["status"] for name, row in found.items()}, {
            "Microsoft Entra ID": "Receiving data", "Palo Alto": "Receiving data", "Fortinet": "No data", "Okta": "No data",
            "Nothing inside": "Not sure", "Odd": "Not sure"})
        self.assertEqual(list(found)[:2], ["Microsoft Entra ID", "Palo Alto"])  # Those that receive data come first.
        entra = found["Microsoft Entra ID"]
        self.assertEqual((entra["receiving"], entra["silent"], entra["last"], entra["tables"]), (["SigninLogs"], ["AuditLogs"], "2026-12-01T16:00:00Z", ["SigninLogs"]))
        self.assertEqual(found["Palo Alto"]["last"], "2026-12-02T10:00:00Z")  # Its own logs, not those of the table it shares.
        self.assertEqual(len(self.azure.sent), 4)  # The Usage table had the answer for the others.
        self.assertTrue(all(sent["timespan"] == "P7D" for sent in self.azure.sent))

    def test_the_ways_microsofts_own_connectors_write_their_queries(self):
        found = self.read([("Okta_V2_CL", "2026-12-01T16:00:00Z"), ("Umbrella_CL", "2026-12-01T17:00:00Z")], contentTemplates=[
            template(config("Okta", {"{{graphQueriesTableName}}": "{{graphQueriesTableName}}|summarize Time = max (TimeGenerated) |where isnotempty(Time)"},
                            graphQueriesTableName="Okta_V2_CL")),
            template(config("Unfilled", {"{{graphQueriesTableName}}": "{{graphQueriesTableName}} | summarize max(TimeGenerated)"})),
            template(config("Umbrella", dict(Umbrella_CL="Umbrella_CL\u200b | where TimeGenerated > ago(12h) | summarize Time = max(TimeGenerated) | where isnotempty(Time)")))])
        self.assertEqual({name: (row["status"], row["receiving"]) for name, row in found.items()}, {
            "Okta": ("Receiving data", ["Okta_V2_CL"]), "Umbrella": ("Receiving data", ["Umbrella_CL"]), "Unfilled": ("Not sure", [])})
        self.assertEqual(self.azure.sent, [])

    def test_connections_without_a_record_are_listed_once(self):
        found = self.read(contentTemplates=[template(config("Microsoft Defender XDR (Preview)", dict(A=plain("A")))), template(config("Microsoft 365", dict(B=plain("B")), id="Office365"))],
                          dataConnectorDefinitions=[dict(name="Mine", properties=dict(connectorUiConfig=config("My API", dict(C=plain("C")))))],
                          dataConnectors=[dict(kind="MicrosoftThreatProtection"), dict(kind="Office365"), dict(kind="AzureSecurityCenter"),
                                          dict(kind="RestApiPoller", properties=dict(connectorDefinitionName="mine")), dict(kind="SomethingNew")])
        self.assertEqual({name: row["status"] for name, row in found.items()}, {
            "Microsoft Defender XDR (Preview)": "No data", "Microsoft 365": "No data", "My API": "No data",
            "Microsoft Defender for Cloud": "Set up", "Something New": "Set up"})

    def test_every_page_is_read_and_a_link_elsewhere_is_refused(self):
        self.assertEqual(self.read(), {})
        first = next(url for url in self.azure.urls if "contentTemplates" in url)
        self.assertIn("$filter=properties/contentKind eq 'DataConnector'&$expand=properties/mainTemplate", first)
        self.assertIn("/subscriptions/s/resourceGroups/rg/providers/Microsoft.OperationalInsights/workspaces/law/", first)
        with self.assertRaisesRegex(Stop, "outside this workspace"): self.read(dataConnectors=dict(value=[], nextLink="https://example.com/x"))
        with self.assertRaisesRegex(Stop, "denied"): self.read(contentTemplates=Stop("denied"))
        with self.assertRaisesRegex(Stop, "doesn't name"): connectors.read(self.azure, dict(raw={}), [], 7)


if __name__ == "__main__":
    unittest.main()
