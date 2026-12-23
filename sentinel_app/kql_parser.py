"""Microsoft's own KQL parser beside the quick check (kql_check): the same parser Azure's query editors use, built from
its open source (assets/kql-parser, tools/kql-parser). It reads the whole language, on this PC; nothing is sent.

It runs as a small program the app keeps open: started once, it answers in a few milliseconds. refine() adds what it
finds to a kql_check report. The two are complementary: kql_check says a slip in plain words and knows the spelling
meant, while the parser is sure about what KQL can't read. It doesn't know any workspace's tables, columns or saved
functions, so what it says about unknown names is left out: Log Analytics has the last word on those.

Where the program can't run (a PC that blocks it, or no .NET Framework), kql_check works alone, as before."""
import atexit
import base64
import bisect
import dataclasses
import queue
import re
import subprocess
import threading
from functools import lru_cache

from . import kql_check
from .paths import ROOT

PROGRAM = ROOT / "assets" / "kql-parser" / "KqlParser.exe"
START_TIMEOUT, TIMEOUT = 15, 2  # Seconds: the first answer waits for .NET to start; later ones take milliseconds.
MAX_FAILURES = 3                # After this many the program is left alone until the app restarts.
# Findings about names it can't know, or about itself, not about the query.
UNKNOWABLE = ("does not refer to", "is not a plug-in", "is not an aggregate or scalar", "Failure in", "reachable cluster",
              "graph model", "exceeds maximum safe limit", "internal failure", "not supported or enabled",
              "Table or graph expected", "Table expected", "Cluster, Database or Table", "does not have the required columns")
MISPLACED = ("KQL can't read the query from here: an operator, a comma or a | may be missing before this, "
             "or a word is misspelt.")


@dataclasses.dataclass(frozen=True)
class Finding:
    start: int     # Characters into the query (line ends count as one).
    length: int
    syntax: bool   # KQL can't read it at all; otherwise what it reads can't be right (a number where text goes…).
    message: str


class Parser:
    """The program and its conversation: one query out, its findings back."""

    def __init__(self, program=PROGRAM):
        self.program, self.process, self.answers = program, None, None
        self.lock, self.failures, self.ready = threading.Lock(), 0, False
        self.wanted = False  # warm() was called: start it again if it ever stops.

    def start(self):
        self.process = subprocess.Popen([str(self.program)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.answers = queue.Queue()
        def listen(stream, answers):
            try:
                for line in stream: answers.put(line.decode("ascii", "replace").rstrip("\r\n"))
            except (OSError, ValueError): pass
            answers.put(None)  # The program ended.
        threading.Thread(target=listen, args=(self.process.stdout, self.answers), daemon=True).start()

    def ask(self, text, timeout):
        """The Findings for ``text``, or None when the program can't answer."""
        if self.failures >= MAX_FAILURES: return None
        try:
            if self.process is None or self.process.poll() is not None: self.start()
            self.process.stdin.write(base64.b64encode(text.encode("utf-8", "replace")) + b"\n"); self.process.stdin.flush()
            lines = []
            while (line := self.answers.get(timeout=timeout)) != ".":
                if line is None or line.startswith("!"): raise OSError("The KQL parser stopped.")
                lines.append(line)
            found = [self.read(line, text) for line in lines]
        except (OSError, ValueError, queue.Empty):
            self.failures += 1; self.stop()
            return None
        self.failures, self.ready = 0, True
        return found

    @staticmethod
    def read(line, text):
        start, length, kind, message = line.split("\t")
        start, length = int(start), int(length)
        if not text.isascii():  # .NET counts UTF-16 units: a character such as an emoji is two.
            units = text.encode("utf-16-le")
            end = len(units[:2 * (start + length)].decode("utf-16-le", "ignore"))
            start = len(units[:2 * start].decode("utf-16-le", "ignore")); length = end - start
        return Finding(start, length, kind == "syntax", base64.b64decode(message).decode("utf-8", "replace"))

    def parse(self, text, wait=False):
        """The Findings, or None. The window never waits for the program to start: until warm() is done it answers
        None, unless ``wait``."""
        if self.wanted and not self.ready and not wait and self.process is None and self.failures < MAX_FAILURES: self.warm()
        if not (self.ready or wait) or not self.lock.acquire(timeout=TIMEOUT if not wait else START_TIMEOUT): return None
        try: return self.ask(text, TIMEOUT if self.ready else START_TIMEOUT)
        finally: self.lock.release()

    def warm(self):
        """Start the program in the background, so it is ready by the time a query is typed."""
        self.wanted = True
        threading.Thread(target=lambda: self.parse("print 1", wait=True), daemon=True).start()

    def stop(self):
        process, self.process, self.ready = self.process, None, False
        if process is None: return
        try: process.stdin.close()  # It ends by itself when there is nothing more to read.
        except OSError: pass
        try: process.wait(1)
        except subprocess.TimeoutExpired:
            process.kill(); process.wait(5)


PARSER = Parser()
atexit.register(PARSER.stop)  # The packaged app unpacks the program to a folder it removes when it closes.


@lru_cache(maxsize=16)
def _known(text):
    found = PARSER.parse(text)
    if found is None: raise LookupError  # Not kept, so the next check asks again.
    return tuple(found)


def findings(text):
    """What the parser says about ``text`` that it can know, or None when it isn't available."""
    try: found = _known(text)
    except LookupError: return None
    return [finding for finding in found if not any(words in finding.message for words in UNKNOWABLE)]


def plain(message):
    """The parser's message in the check's own words where its are terse."""
    if message.startswith("Expected: ;"): return MISPLACED
    if message.startswith("Expected: "): return "KQL expected " + message[len("Expected: "):] + " here."
    keyword = re.match(r"Missing expression: If the keyword '([^']+)'", message)
    if keyword: return f"Something is missing here: {keyword[1]} can't come next."
    if message.rstrip(".") == "Missing expression": return "A value or an expression is missing here."
    return message.rstrip(".") + "."


def refine(report):
    """``report`` (kql_check.check) with the parser's findings added.

    A slip kql_check has already explained is not said twice; if it is why KQL can't read the query, it becomes an
    error. Only the parser's first syntax problem is added, since what follows one is often its echo."""
    found = findings(report.text) if report.text.strip() else None
    if not found: return report
    if any(finding.syntax for finding in found): found = [finding for finding in found if finding.syntax]  # The rest is a guess.
    source = kql_check._Source(report.text)
    steps = [token.start for token in report.tokens if token.kind in ("pipe", "semi")]
    step = lambda offset: bisect.bisect_right(steps, offset)
    offset = lambda issue: source.starts[issue.line - 1] + issue.column
    issues, echo = list(report.issues), False
    for finding in sorted(found, key=lambda finding: finding.start):
        causes = [issue for issue in issues if offset(issue) < max(finding.start + finding.length, finding.start + 1) and
                  (issue.severity == "error" or (issue.breaks and step(offset(issue)) == step(finding.start)))]
        if causes:
            if finding.syntax:
                echo = True
                issues = [dataclasses.replace(issue, severity="error") if issue in causes else issue for issue in issues]
            continue
        if finding.syntax and echo: continue
        echo = echo or finding.syntax
        start = min(finding.start, len(report.text.rstrip()) - 1)  # What is missing at the end is marked on the last character.
        issues.append(source.issue("error" if finding.syntax else "warning", start, max(1, finding.length), plain(finding.message)))
    issues.sort(key=lambda issue: (issue.line, issue.column, issue.severity != "error"))
    report.issues = issues[:kql_check.MAX_ISSUES]
    return report


def check(query):
    """kql_check.check and the parser together: what the builder and Rule tuning go by."""
    return refine(kql_check.check(query))
