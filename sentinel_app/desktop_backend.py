"""Desktop onboarding backend. Network operations only occur after a UI action."""
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import urlopen
from .auth_recovery import AuthenticationRequired, SignInCancelled, signin_was_cancelled, azure_error, recovery_scope
from .signin_process import run_query, run_signin
from .lighthouse_onboarding import CLI, Onboard, Stop, guid, require

from .same_tenant_onboarding import SameTenantOnboard, validate_app_config, onboarding_mode
from .gov_onboarding import GOV_CLOUD, DEFAULT_LABEL, GovOnboard, validate_gov_config

from .paths import ROOT as BASE, DATA

def fingerprint(config, mode, principals):
    return hashlib.sha256(json.dumps([config, mode, principals], sort_keys=True).encode()).hexdigest()

def workspace_record(item, subscription, tenant):
    resource_id = item.get("id", "")
    match = re.fullmatch(r"/subscriptions/([^/]+)/resourceGroups/([^/]+)/providers/Microsoft\.OperationalInsights/workspaces/([^/]+)",
                         resource_id, flags=re.I)
    require(match is not None, "Azure returned an invalid workspace resource ID.")
    require(match[1].lower() == subscription.lower(), "Workspace belongs to a different subscription.")
    return dict(tenant_id=guid(tenant, "tenant"), subscription_id=guid(subscription, "subscription"),
                resource_group=match[2], workspace_name=match[3],
                workspace_id=guid(item.get("customerId"), "workspace GUID"), resource_id=resource_id)

CYBERQP_PORTALS = {
    "US": "https://admin.getquickpass.com/",
    "EU": "https://eu-admin.getquickpass.com/",
    "Canada": "https://ca.admin.cyberqp.com/",
}

def validate_tenant_hint(value):
    hint = (value or "").strip().lower()
    guidance = ("Enter the client's Directory (tenant) ID or verified tenant domain "
                "(for example client.onmicrosoft.com). An Azure portal URL is not a tenant. "
                "Find the ID in Microsoft Entra ID > Overview.")
    portals = {"azure.portal.com", "portal.azure.com", "entra.microsoft.com",
               "login.microsoftonline.com", "portal.office.com", "admin.microsoft.com",
               "azure.microsoft.com"}
    require(hint not in portals and "://" not in hint and "/" not in hint and "@" not in hint, guidance)
    if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", hint):
        return guid(hint, "tenant ID")
    labels = hint.split(".")
    require(len(hint) <= 253 and len(labels) >= 2 and not all(x.isdigit() for x in labels)
            and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", x) for x in labels)
            and re.search(r"[a-z]", labels[-1]), guidance)
    return hint

OPENID_URL = "https://login.microsoftonline.com/{}/v2.0/.well-known/openid-configuration"


def detect_cloud(tenant_hint, fetch=None):
    """Azure CLI cloud for a tenant, from Entra's public tenant discovery document.

    GCC High and DoD tenants report cloud_instance_name microsoftonline.us and must sign
    in to Azure Government. GCC (moderate) is commercial Azure. Vanity domains hide the
    difference, so ask Entra rather than guessing from the name. With no tenant, or if
    discovery is unreachable, stay on Azure public cloud.
    Returns (cloud_name, note)."""
    if not tenant_hint:
        return "AzureCloud", ""
    def default_fetch(url):
        with urlopen(url, timeout=15) as response:
            return response.read(65536)
    try:
        data = json.loads((fetch or default_fetch)(OPENID_URL.format(quote(tenant_hint, safe=""))))
    except (URLError, OSError, ValueError) as error:
        return "AzureCloud", "Couldn't check which Microsoft cloud the tenant uses (" + str(error)[:120] + "); using Azure public cloud."
    if isinstance(data, dict) and data.get("cloud_instance_name") == "microsoftonline.us":
        return GOV_CLOUD, "GCC High tenant detected; signing in to Azure Government."
    return "AzureCloud", ""


class Session:
    def __init__(self, folder=None, logger=None):
        self.folder = Path(folder or DATA / "sessions" / str(uuid.uuid4()))
        self.folder.mkdir(parents=True, exist_ok=True)
        self.log = logger or (lambda message: None)
        self.env = dict(os.environ, AZURE_CONFIG_DIR=str(self.folder),
                        AZURE_CORE_LOGIN_EXPERIENCE_V2="off",
                        AZURE_CORE_ONLY_SHOW_ERRORS="false",
                        AZURE_CORE_ENABLE_BROKER_ON_WINDOWS="false",
                        MSYS_NO_PATHCONV="1", MSYS2_ARG_CONV_EXCL="*",
                        PYTHONIOENCODING="utf-8")
        self.az_exe = shutil.which("az")
        self.gh_exe = shutil.which("gh")
        self.cloud = "AzureCloud"
        self.account = None
        self.login_tenant = ""
        self.login_diagnostics = ""
        self.signed_in = False
        self._signin_cancel = None

    def execute(self, executable, args, data=None, timeout=900, cancel=None):
        """Run a tool. ``cancel`` (an Event) makes it stoppable, for ``az rest`` reads only: stopping a
        deployment halfway would leave its outcome unknown."""
        require(executable, "Required tool is missing. Install Azure CLI / GitHub CLI and restart this app.")
        auth_command = executable == self.az_exe and (
            tuple(args[:1]) in (("login",), ("logout",)) or tuple(args[:2]) in (("cloud", "show"), ("cloud", "set")))
        # The MSI wrapper invokes this exact interpreter. Bypass cmd.exe so REST
        # query separators, percent escapes and pagination links remain literal.
        if executable == self.az_exe and Path(executable).name.lower() == "az.cmd":
            interpreter = Path(executable).parent.parent / "python.exe"
            if interpreter.is_file():
                executable = str(interpreter)
                args = ["-IBm", "azure.cli", *args]
        if executable.lower().endswith((".cmd", ".bat")):
            require(all(not re.search(r'[&|<>^%!\r\n"]', str(x)) for x in args),
                    "An argument contains unsupported Windows shell characters.")
        if self._signin_cancel is not None:
            require(auth_command, "Only authentication commands can use sign-in cancellation.")
            # Authentication owns a direct process. A shell wrapper could leave
            # its Python child waiting after cancellation, so require the normal
            # Azure CLI interpreter resolved above for Windows cmd installations.
            require(not executable.lower().endswith((".cmd", ".bat")),
                    "Cannot safely cancel this Azure CLI wrapper. Repair the Azure CLI installation and restart the app.")
            return run_signin([executable, *map(str, args)], self.env, self._signin_cancel, timeout)
        if cancel is not None:
            require(self._is_query(args), "Only log queries can be cancelled.")
            require(not executable.lower().endswith((".cmd", ".bat")),  # As above: the wrapper's child would live on.
                    "Cannot safely cancel this Azure CLI wrapper. Repair the Azure CLI installation and restart the app.")
            return run_query([executable, *map(str, args)], self.env, cancel, timeout)
        try:
            result = subprocess.run([executable, *map(str, args)], input=data or "", text=True,
                encoding="utf-8", errors="replace", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=self.env, shell=False, timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise Stop("The operation timed out. A cloud change may still be running; inspect its status before retrying.")
        return result

    @staticmethod
    def _is_query(args):
        """``az rest`` against a workspace's query endpoint of the Log Analytics API (after any interpreter
        arguments), which only reads."""
        args = [str(arg) for arg in args]
        return "rest" in args[:3] and "--url" in args[:-1] and re.fullmatch(
            r"https://api\.loganalytics\.io/v1/workspaces/[0-9a-f-]{36}/query", args[args.index("--url") + 1]) is not None

    def authentication_tenant(self):
        return (self.account or {}).get("tenantId") or self.login_tenant

    def az(self, *args, timeout=None, cancel=None):
        """Run Azure CLI and return its JSON. ``timeout`` (seconds) replaces execute's default for a
        read that should give up sooner, such as a test query. ``cancel`` (an Event) stops a log query."""
        signing_in = bool(args and args[0] == "login")
        # Azure CLI emits its claims-challenge recovery command as a warning.
        flags = ["--output", "json"]
        extra = {} if timeout is None else {"timeout": timeout}
        if cancel is not None: extra["cancel"] = cancel
        result = self.execute(self.az_exe, [*args, *flags], **extra)
        details = result.stderr.strip()
        if signing_in:
            self.login_diagnostics = details
            self.signed_in = result.returncode == 0
        if result.returncode:
            if signing_in and signin_was_cancelled(details):
                raise SignInCancelled()
            raise azure_error(details or "Azure operation failed.", self.authentication_tenant())
        # Successful multi-tenant login can still report a failed tenant on stderr.
        if signing_in and details:
            self.log("Azure sign-in details: " + str(azure_error(details, self.login_tenant)))
        return json.loads(result.stdout) if result.stdout.strip() else None

    def login(self, tenant_hint="", resource=None, claims=None, allow_empty=False):
        tenant_hint = validate_tenant_hint(tenant_hint) if tenant_hint.strip() else ""
        self.login_tenant = tenant_hint
        self.login_diagnostics = ""
        self.signed_in = False
        self.log("Complete Microsoft sign-in with the client's authorized account and MFA.")
        args = ["login", "--allow-no-subscriptions"]
        if tenant_hint:
            args.extend(["--tenant", tenant_hint])
        if resource is not None:
            require(tenant_hint, "Enter the client tenant ID or verified domain before recovering authentication.")
            args.extend(["--scope", recovery_scope(self.az("cloud", "show"), resource)])
            if claims:
                args.extend(["--claims-challenge", claims])
        accounts = self.az(*args) or []
        subscriptions = [x for x in accounts if x.get("id") != x.get("tenantId")]
        if re.fullmatch(r"[0-9a-fA-F-]{36}", tenant_hint):
            require(all(x["tenantId"].lower() == tenant_hint.lower() for x in (accounts if allow_empty else subscriptions)),
                    "Sign-in returned a different tenant.")
        if not subscriptions:
            if self.login_diagnostics:
                if signin_was_cancelled(self.login_diagnostics):
                    raise SignInCancelled()
                problem = azure_error(self.login_diagnostics, tenant_hint)
                if isinstance(problem, AuthenticationRequired):
                    raise problem
            if allow_empty:
                require(accounts, "Azure did not return a tenant account. Sign in to the client tenant again.")
                self.log("Signed in without visible subscriptions. Review Azure access management to continue.")
                return []
            # Kept short: the Sign in card shows the first line, and advice.py says what to do next.
            raise Stop("Sign-in returned no accessible Azure subscriptions.\n" + self.login_diagnostics)
        return subscriptions

    def prepare_cloud(self, tenant_hint=""):
        """Point this session's Azure CLI at the tenant's cloud before sign-in.

        Each app session has its own Azure CLI folder, so switching to Azure Government
        here never changes the cloud your terminal uses."""
        tenant_hint = validate_tenant_hint(tenant_hint) if tenant_hint.strip() else ""
        cloud, note = detect_cloud(tenant_hint)
        if note: self.log(note)
        if cloud != self.cloud:
            self.az("cloud", "set", "--name", cloud)
            self.cloud = cloud
        return cloud

    def refresh_subscriptions(self):
        rows=self.az("account","list","--all","--refresh") or []
        return [r for r in rows if r.get("id") != r.get("tenantId")]

    def check_subscription(self, subscription):
        subscription=guid(subscription.strip(),"subscription ID")
        account=self.az("account","show")
        cloud=self.az("cloud","show")
        endpoint=cloud["endpoints"]["resourceManager"].rstrip("/")
        report=["Signed in: "+account.get("user",{}).get("name","unknown"),
                "Authentication tenant: "+account["tenantId"],"Cloud: "+cloud["name"],
                "Requested subscription ID: "+subscription]
        try:
            sub=self.az("rest","--method","get","--url",endpoint+"/subscriptions/"+subscription+"?api-version=2022-12-01")
        except AuthenticationRequired:
            raise
        except Stop as error:
            return "\n".join(report)+"\nSubscription lookup failed:\n"+str(error)
        require(sub.get("subscriptionId","").lower()==subscription,"Subscription response mismatch.")
        report.extend(["Subscription name: "+sub.get("displayName","unknown"),
                       "Subscription state: "+sub.get("state","unknown"),
                       "Tenant ID: "+sub.get("tenantId","Not returned by Azure")])
        try:
            result=self.az("rest","--method","get","--url",endpoint+"/subscriptions/"+subscription+
                           "/providers/Microsoft.OperationalInsights/workspaces?api-version=2025-07-01")
            rows=result.get("value",[])
            for item in rows:
                record=workspace_record(dict(id=item["id"],customerId=item.get("properties",{}).get("customerId")),
                                        subscription,sub.get("tenantId"))
                report.extend(["", "Resource group: "+record["resource_group"],
                               "Workspace name: "+record["workspace_name"],"Workspace ID: "+record["workspace_id"]])
            if not rows: report.append("No accessible workspaces returned by Azure in this subscription.")
            if result.get("nextLink"): report.append("Additional workspace pages exist; this diagnostic shows the first page.")
        except AuthenticationRequired:
            raise
        except Stop as error:
            report.append("Workspace lookup failed:\n"+str(error))
        return "\n".join(report)

    def discover(self, subscription, tenant):
        self.az("account", "set", "--subscription", subscription)
        account = self.az("account", "show")
        require(account["tenantId"].lower() == tenant.lower() and account["id"].lower() == subscription.lower(),
                "Active Azure account does not match the selected client/subscription.")
        self.account = account
        self.log("Reading accessible Log Analytics workspaces in the selected subscription...")
        rows = self.az("monitor", "log-analytics", "workspace", "list", "--subscription", subscription)
        return [workspace_record(x, subscription, tenant) for x in rows]

    def verify(self, config):
        account = self.az("account", "show")
        require(account["id"].lower() == config["subscription_id"].lower() and
                account["tenantId"].lower() == config["tenant_id"].lower(), "Session/destination mismatch. Sign in again.")
        return account

    def logout(self):
        if self.az_exe:
            try:
                self.az("logout")
            except Stop as error:
                if "there are no active accounts" not in str(error).lower():
                    raise
                self.log("No Azure account is active in this app session; continuing.")
        self.account = None
        self.signed_in = False

REPOSITORY_PATH = re.compile(r"^/?repos/([^/?\s]+)/([^/?\s]+)")


class DesktopCLI(CLI):
    def __init__(self, session, apply):
        self.apply = apply
        self.session = session
        self.azure, self.github = session.az_exe, session.gh_exe
        require(self.azure and self.github, "Full onboarding requires both Azure CLI and GitHub CLI.")

    def run(self, executable, args, write=False, data=None, missing=False):
        require(not write or self.apply, "Write blocked: run a reviewed plan before applying.")
        self.session.log(("Applying: " if write else "Checking: ") + self.describe(executable, args))
        result = self.session.execute(executable, args, data)
        if result.returncode:
            if missing and re.search(r"HTTP 404\b", result.stderr):
                return None
            details = result.stderr.strip() or "Operation failed."
            if executable == self.azure:
                raise azure_error(details, self.session.authentication_tenant())
            if re.search(r"HTTP 404\b", details):
                details = self.unseen_repository(args) or details
            raise Stop(details)
        return json.loads(result.stdout) if result.stdout.strip() else None

    def describe(self, executable, args):
        """What Session activity says a call does: 'GitHub GET repos/…' for a GitHub API call (its first words
        are only 'api --hostname github.com'), else the command's first three words."""
        args = [str(a) for a in args]
        if executable == self.github and "--method" in args:
            path = args[args.index("--input") - 1] if "--input" in args else args[-1]
            return "GitHub " + args[args.index("--method") + 1] + " " + path
        return " ".join(args[:3])

    def unseen_repository(self, args):
        """For a GitHub 'Not Found': when the repository itself is what GitHub CLI's account can't see, say so and
        name the account. GitHub answers Not Found, not Forbidden, for a private repository an account can't see,
        so a bare 'HTTP 404' reads like a typo. None when the repository is visible (something in it is missing)."""
        match = next(filter(None, (REPOSITORY_PATH.match(str(a)) for a in args)), None)
        if not match: return None
        repo = match.group(1) + "/" + match.group(2)
        try:
            if self.session.execute(self.github, ["api", "repos/" + repo, "--jq", ".full_name"]).returncode == 0:
                return None
            login = self.session.execute(self.github, ["api", "user", "--jq", ".login"])
            account = login.stdout.strip() if login.returncode == 0 else ""
        except Exception:  # Only the explanation is lost; the original message still stops the run.
            return None
        return ((f"GitHub CLI is signed in as {account}, which" if account else "The account GitHub CLI is signed in "
                 "with") + f" can't see {repo}. Switch GitHub CLI to an account that can (gh auth switch), then try "
                "again.")

def config_from_workspace(workspace, client, label, fields, extras=None):
    """Build a delegation onboarding config from a discovered workspace.

    Under the Lighthouse model the per-client fields are gone: no app owners, no
    OIDC subject format, no per-client reviewers or environments, no human groups.
    What remains constant for every client comes from settings - the managing
    tenant, the three pipeline group Object IDs, and the two shared environment
    names."""
    require(workspace, "Select a discovered workspace first.")
    constants = ("managing_tenant_id", "deploy_group_object_id", "read_group_object_id",
                 "engineer_group_object_id", "preview_environment", "production_environment")
    for key in constants:
        require(fields.get(key), f"Missing {key}. Set the managing tenant, the three pipeline "
                                 "group Object IDs and the two shared environment names in settings.")
    config = dict(tenant_id=workspace["tenant_id"], subscription_id=workspace["subscription_id"],
                  resource_group=workspace["resource_group"], workspace_name=workspace["workspace_name"],
                  client=client, workspace_label=label,
                  github_owner=fields["github_owner"], github_repo=fields["github_repo"],
                  managing_tenant_id=fields["managing_tenant_id"],
                  deploy_group_object_id=fields["deploy_group_object_id"],
                  read_group_object_id=fields["read_group_object_id"],
                  engineer_group_object_id=fields["engineer_group_object_id"],
                  preview_environment=fields["preview_environment"],
                  production_environment=fields["production_environment"],
                  initial_rule_path=fields["rule_path"],
                  allow_missing_mitre=fields["allow_missing_mitre"])
    for key in ("msp_offer_name", "delegation_location"):
        if fields.get(key):
            config[key] = fields[key]
    # Validation derives target; do not include that internal field in exported configuration.
    validate_app_config(config)
    return config

def gov_config_from_workspace(workspace, client, label, settings, rule_path="", allow_missing_mitre=True):
    """Settings for GCC High onboarding of the selected workspace. Only the GitHub
    repository has to be saved; the shared environment names default to the ones
    every commercial client already uses."""
    require(workspace, "Select the client's workspace first.")
    require(settings.get("github_owner") and settings.get("github_repo"),
            "Set the rule library (organization and repository) on Connect first.")
    config = dict(tenant_id=workspace["tenant_id"], subscription_id=workspace["subscription_id"],
                  resource_group=workspace["resource_group"], workspace_name=workspace["workspace_name"],
                  client=client, workspace_label=label or DEFAULT_LABEL,
                  github_owner=settings["github_owner"], github_repo=settings["github_repo"],
                  preview_environment=settings.get("preview_environment") or "sentinel-preview",
                  production_environment=settings.get("production_environment") or "sentinel-production",
                  initial_rule_path=rule_path, allow_missing_mitre=allow_missing_mitre)
    for key in ("app_name_prefix", "subject_format"):
        if settings.get(key):
            config[key] = settings[key]
    validate_gov_config(config)
    return config


def gov_run(session, config, apply=False):
    """Preview or apply GCC High onboarding. Returns (summary, full output)."""
    config = validate_gov_config(config)
    require(session.cloud == GOV_CLOUD, "Sign in to the client's GCC High tenant first.")
    session.verify(config)
    folder = DATA / "runs" / config["target"]
    folder.mkdir(parents=True, exist_ok=True)
    lock = folder / "onboarding.lock"
    acquired = False
    try:
        if apply:
            try:
                with lock.open("x") as file:
                    file.write(str(os.getpid()))
                acquired = True
            except FileExistsError:
                raise Stop("An onboarding lock exists. Check whether an earlier run is active before retrying.")
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                GovOnboard(config, DesktopCLI(session, apply), folder / "onboarding.state.json").run()
        except Stop as error:
            raise Stop(buffer.getvalue() + "\nSTOPPED: " + str(error) +
                       ("\nChanges may be partial. Correct the issue and apply again; finished steps are skipped."
                        if apply else "")) from None
        finally:
            session.log(buffer.getvalue())
        summary = ("GCC High onboarding applied; review the pull request." if apply else
                   "GCC High onboarding plan ready. Nothing changed.")
        return summary, buffer.getvalue()
    finally:
        if acquired:
            lock.unlink()


def permission_run(session, workspace, target, principals, apply=False):
    """Retired. Kept so the UI reports why rather than failing obscurely."""
    raise Stop(
        "Permissions-only mode is retired. Client access is now granted by an Azure Lighthouse "
        "delegation that assigns built-in roles to managing-tenant groups, not by per-client "
        "custom roles on per-client service principals. Use full onboarding, which deploys the "
        "delegation and opens the target pull request.")

def full_run(session, config, apply=False):
    """Plan or apply onboarding for the selected workspace; returns the one-line summary."""
    return onboard_run(session, config, apply)[0]


class LiveOutput(io.StringIO):
    """A run's printed output: kept whole, and passed to ``log`` a line at a time as it is printed, so Session
    activity follows each step while the run is still going."""

    def __init__(self, log):
        super().__init__()
        self.log, self.pending = log, ""

    def write(self, text):
        *lines, self.pending = (self.pending + text).split("\n")
        for line in lines:
            if line.strip(): self.log(line.rstrip())
        return super().write(text)

    def finish(self):
        """Log a last line printed without a newline."""
        if self.pending.strip(): self.log(self.pending.rstrip())
        self.pending = ""


def onboard_run(session, config, apply=False):
    """Plan or apply Lighthouse (or same-tenant) onboarding with the app's sign-in. Returns (summary, the run's
    full output); a stopped run raises Stop carrying that output, then 'STOPPED: <reason>'. The output also goes
    to session.log a line at a time as it is printed."""
    validate_app_config(config)
    session.verify(config)
    target = config["client"] + "-" + config["workspace_label"]
    folder = DATA / "runs" / target
    folder.mkdir(parents=True, exist_ok=True)
    state = folder / "onboarding.state.json"
    lock = folder / "onboarding.lock"
    acquired = False
    try:
        if apply:
            try:
                with lock.open("x") as file:
                    file.write(str(os.getpid()))
                acquired = True
            except FileExistsError:
                raise Stop("An onboarding lock exists. Check whether an earlier run is active before retrying.")
        buffer = LiveOutput(session.log)
        try:
            with contextlib.redirect_stdout(buffer):
                runner = SameTenantOnboard if onboarding_mode(config) == "same-tenant" else Onboard
                runner(config, DesktopCLI(session, apply), state, BASE / "templates" / "lighthouse-onboard.json").run()
        except Stop as error:
            raise Stop(buffer.getvalue() + "\nSTOPPED: " + str(error) +
                       ("\nChanges may be partial. Correct the issue and onboard again; finished steps are skipped."
                        if apply else "")) from None
        finally:
            buffer.finish()
        if onboarding_mode(config) == "same-tenant":
            summary = ("Same-tenant registration prepared; review the target pull request. No Azure resources changed."
                       if apply else "Same-tenant setup plan completed; no resources changed.")
        else:
            summary = "Full onboarding completed." if apply else "Full onboarding plan completed; no cloud resources changed."
        return summary, buffer.getvalue()
    finally:
        if acquired:
            lock.unlink()
