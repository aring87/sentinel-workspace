"""Microsoft's KQL parser beside the quick check: the program itself (it runs on this PC and calls nothing), how its
findings join kql_check's, and what happens where it can't run."""
import hashlib
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from sentinel_app import kql_check, kql_parser, log_sources
from sentinel_app.kql_parser import Finding, Parser
from test_kql_check import CLEAN

# Shapes from common Sentinel rules: the parser must pass each without a word.
REAL = (
    'let timeframe = 1d;\nSigninLogs\n| where TimeGenerated >= ago(timeframe)\n| where ResultType !in ("0", "50125")\n'
    '| extend OS = tostring(DeviceDetail.operatingSystem)\n| summarize StartTime = min(TimeGenerated), IPs = make_set(IPAddress, 100), '
    'Failed = count() by UserPrincipalName, bin(TimeGenerated, 1h)\n| where Failed >= 3 and array_length(IPs) > 1\n'
    '| extend Name = tostring(split(UserPrincipalName, "@")[0])',
    'SecurityEvent\n| where EventID in (4728, 4732)\n| where AccountType =~ "User" and MemberName !endswith "$"\n'
    '| parse EventData with * \'SubjectUserName">\' Actor "<" *\n| join kind=leftanti (\n    SecurityEvent\n'
    '    | where TimeGenerated between (ago(14d) .. ago(1d))\n    | distinct TargetAccount\n) on TargetAccount\n'
    '| order by TimeGenerated desc nulls last',
    'let iocs = externaldata(ip:string)[@"https://example.com/i.csv"] with (format="csv", ignoreFirstRecord=true);\n'
    'CommonSecurityLog\n| where Activity has_any ("THREAT", "TRAFFIC") and DestinationIP in (iocs)\n'
    '| extend Bytes = tolong(SentBytes) + tolong(ReceivedBytes)\n'
    '| summarize arg_max(TimeGenerated, *), Total = sum(Bytes), percentiles(Bytes, 50, 95) by SourceIP\n| top 100 by Total desc',
    'OfficeActivity\n| where Operation in~ ("New-InboxRule", "Set-InboxRule")\n| extend p = parse_json(Parameters)\n'
    '| mv-apply p on (where p.Name in ("ForwardTo", "RedirectTo") | extend Fwd = tostring(p.Value))\n'
    '| where isnotempty(Fwd) and Fwd !contains "@example.com"\n| project TimeGenerated, UserId, Operation, Fwd',
    'AzureActivity\n| where OperationNameValue =~ "MICROSOFT.AUTHORIZATION/ROLEASSIGNMENTS/WRITE"\n'
    '| extend role = tostring(parse_json(tostring(todynamic(Properties).requestbody)).Properties.RoleDefinitionId)\n'
    '| where role matches regex @"8e3af657|18d7d88d"\n'
    '| make-series Count = count() default = 0 on TimeGenerated from ago(7d) to now() step 1d by Caller\n'
    "| extend (anomalies, score, baseline) = series_decompose_anomalies(Count, 1.5, -1, 'linefit')\n"
    '| mv-expand Count to typeof(double), TimeGenerated to typeof(datetime)',
    'union withsource=TableName isfuzzy=true\n    (SigninLogs | where ResultType == 0),\n    (AADNonInteractiveUserSignInLogs)\n'
    '| lookup kind=leftouter (IdentityInfo | summarize arg_max(TimeGenerated, *) by AccountUPN) on '
    '$left.UserPrincipalName == $right.AccountUPN\n| extend geo = geo_info_from_ip_address(IPAddress)\n'
    '| summarize dcount(tostring(geo.country)) by UserPrincipalName',
    "_GetWatchlist('HighValueAssets')\n| join kind=inner (Heartbeat | summarize LastSeen = max(TimeGenerated) by Computer) on "
    "$left.SearchKey == $right.Computer\n| invoke MyFunction(1)\n| evaluate bag_unpack(Extra)\n| take 50",
    'let f = (T:(User:string, TimeGenerated:datetime), w:timespan = 1h) {\n    T | summarize c = count() by User, bin(TimeGenerated, w)\n};\n'
    'imAuthentication(starttime=ago(1h))\n| invoke f(30m)\n| where c > 5 and User !has "test"\n| sort by c desc, User asc',
    'search in (SecurityEvent, Syslog) "mimikatz"\n| project-keep TimeGenerated\n| serialize | extend rn = row_number()',
    log_sources.QUERY,
)
WINDOWS = sys.platform == "win32"


def fresh(text):
    kql_parser._known.cache_clear()
    return kql_parser.check(text)


def quiet():
    """Stop the shared parser and forget its answers: every other test expects the quick check alone."""
    kql_parser.PARSER.stop(); kql_parser._known.cache_clear()


def lines(report):
    return [(issue.severity, str(issue)) for issue in report.issues]


@unittest.skipUnless(WINDOWS, "The parser program is for Windows.")
class ProgramTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(quiet)
        assert kql_parser.PARSER.parse("print 1", wait=True) == []

    def test_correct_queries_pass_clean(self):
        for query in REAL + tuple(query for query in CLEAN if "in (materialize(" not in query):  # Which KQL doesn't take.
            with self.subTest(query=query[:60]): self.assertEqual(lines(fresh(query)), [])

    def test_it_finds_what_the_quick_check_cannot_and_where(self):
        for query, place, words, severity in (
                ("T | project a b", "Line 1, column 15", "expected ,", "error"),
                ("T\n| sort a desc", "Line 2, column 8", "expected by", "error"),
                ("T | top by x", "Line 1, column 8", "by can't come next", "error"),
                ("T | where a == 1 and", "Line 1, column 20", "missing here", "error"),
                ("let x = 5 T | take x", "Line 1, column 11", "may be missing before this", "error"),
                ("T | extend x = strlen(5, 6)", "Line 1, column 16", "expects 1 argument", "warning"),
                ("T | where dcount(a) > 1", "Line 1, column 11", "not allowed in this context", "warning")):
            with self.subTest(query=query):
                self.assertEqual(kql_check.check(query).issues, [])
                (found, text), = lines(fresh(query))
                self.assertEqual(found, severity); self.assertTrue(text.startswith(place), text); self.assertIn(words, text)

    def test_a_slip_the_quick_check_explains_keeps_its_words_and_fix_and_becomes_an_error(self):
        for query, expected in (("SignLogs\n| wher a == 1 && b", [("warning", "SigninLogs"), ("error", "where"), ("error", "and")]),
                                ('T | where c contians "x"', [("error", "contains")])):
            self.assertEqual([(issue.severity, issue.fix) for issue in fresh(query).issues], expected)
        self.assertEqual(lines(fresh("T | where a = 1")), [("warning", "Line 1, column 13: Use == to compare in where (= names a column).")])
        self.assertEqual(len(fresh("T | where (a == 1").issues), 1)  # Said once.

    def test_unknown_names_are_left_to_log_analytics(self):
        self.assertEqual(lines(fresh("Custom_CL | where Anything_s == MyFunction(1) | invoke Other()")), [])

    def test_places_are_right_after_an_emoji_and_windows_line_ends(self):
        self.assertTrue(lines(fresh('T | extend e = "\U0001f600" | project a b'))[0][1].startswith("Line 1, column 32"))
        self.assertTrue(lines(fresh("T\r\n| project a b"))[0][1].startswith("Line 2, column 13"))

    def test_it_answers_quickly_once_started(self):
        started = time.monotonic()
        for index in range(20): fresh(REAL[0] + f"\n| take {index}")
        self.assertLess(time.monotonic() - started, 5)

    def test_it_ends_with_the_app_and_starts_again_if_it_died(self):
        parser = Parser()
        self.assertEqual(parser.parse("print 1", wait=True), [])
        parser.wanted = True  # As warm() leaves it in the app.
        parser.process.kill(); parser.process.wait(5)
        end = time.monotonic() + 20
        while parser.parse("print 1") is None and time.monotonic() < end: time.sleep(.05)
        self.assertEqual(parser.parse("print 1"), [])
        process = parser.process; parser.stop()
        self.assertIsNotNone(process.poll())

    def test_it_holds_no_path_of_the_pc_that_built_it_and_ships_its_licence(self):
        folder = kql_parser.PROGRAM.parent
        for name in ("KqlParser.exe", "Kusto.Language.dll"):
            data = (folder / name).read_bytes()
            for text in ("C:\\Users\\", "\\AppData\\"):
                self.assertNotIn(text.encode("ascii"), data); self.assertNotIn(text.encode("utf-16-le"), data)
        self.assertIn("Apache License", (folder / "LICENSE.txt").read_text(encoding="utf-8"))
        self.assertIn("assets/kql-parser;assets/kql-parser", (folder.parents[1] / "Build-Exe.cmd").read_text())


class FallbackTests(unittest.TestCase):
    def test_a_pc_that_cannot_run_it_keeps_the_quick_check(self):
        with tempfile.TemporaryDirectory() as folder:
            parser = Parser(Path(folder) / "missing.exe")
            with patch.object(kql_parser, "PARSER", parser):
                for _ in range(5): self.assertIsNone(parser.parse("T", wait=True))
                self.assertEqual(parser.failures, kql_parser.MAX_FAILURES)  # Then it stops trying.
                self.assertEqual(lines(fresh("T | wher x")), [("warning", "Line 1, column 5: KQL has no wher step. Did you mean where?")])

    def test_the_window_never_waits_for_it_to_start(self):
        parser = Parser()
        with patch.object(parser, "ask") as ask: self.assertIsNone(parser.parse("T"))
        ask.assert_not_called()

    def test_a_program_that_hangs_is_given_up_on(self):
        parser = Parser(); real = subprocess.Popen
        with patch.object(kql_parser.subprocess, "Popen", side_effect=lambda *a, **k: real([sys.executable, "-c", "input(); input()"], **k)), \
                patch.object(kql_parser, "START_TIMEOUT", .5):
            self.assertIsNone(parser.parse("T", wait=True))
        self.assertIsNone(parser.process); self.assertEqual(parser.failures, 1)

    def test_only_the_first_problem_the_parser_adds_is_shown(self):
        found = [Finding(4, 1, True, "Expected: ,"), Finding(9, 1, True, "Expected: )"), Finding(2, 1, False, "A guess")]
        with patch.object(kql_parser, "findings", return_value=found):
            self.assertEqual(lines(kql_parser.check("T | take 1 2 3")), [("error", "Line 1, column 5: KQL expected , here.")])


if __name__ == "__main__":
    unittest.main()
