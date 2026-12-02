"""Read-only repository catalog. Never imports or executes repository scripts."""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote

MAX_FILE = 2 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_FILES = 5000
BLOB_WORKERS = 8


def blob_cache():
    """Where fetched file contents are kept between reads, by Git blob SHA. A blob's SHA is a hash of its
    content, so a cached copy never goes stale: a refresh downloads only files that are new or changed,
    instead of one request per file (about 1,650 for the library, against GitHub's 5,000 an hour)."""
    from .paths import DATA
    return Path(DATA) / "github-cache" / "blobs"


def git_blob_sha(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def rate_limit_message(stderr, executable=None):
    """The plain message for a GitHub CLI failure caused by GitHub's request limits, or None. ``stderr`` is
    the CLI's error output (text or bytes). The hourly limit's reset time comes from GitHub's rate_limit
    endpoint, which doesn't count against the limit."""
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else str(stderr or "")
    if "rate limit" not in text.lower(): return None
    if "secondary rate limit" in text.lower():
        return ("GitHub is briefly limiting requests from your account (too many in a short time). "
                "Wait a few minutes, then try again.")
    reset = ""
    executable = executable or shutil.which("gh")
    if executable:
        try:
            result = subprocess.run([executable, "api", "--hostname", "github.com", "rate_limit",
                                     "--jq", ".resources.core.reset"], capture_output=True, text=True, timeout=20,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            reset = datetime.fromtimestamp(int(result.stdout.strip())).strftime("%H:%M") if result.returncode == 0 else ""
        except (OSError, ValueError, subprocess.TimeoutExpired):
            reset = ""
    return ("GitHub's hourly request limit for your account is used up"
            + (f"; it resets at {reset}" if reset else "; it resets within the hour")
            + ". Try again then. The limit is per GitHub account, so other people aren't affected.")


class CatalogError(ValueError):
    pass


def category(path):
    p = PurePosixPath(path)
    if p.is_absolute() or any(x in ("..", ".") for x in path.split("/")) or "\\" in path:
        return None
    if p.suffix.lower() not in (".yml", ".yaml"):
        return None
    if len(p.parts) >= 3 and p.parts[0] == "clients":
        return "clients"
    if len(p.parts) >= 3 and p.parts[:2] == ("rules", "sentinel"):
        return "rules"
    return None


def parse_yaml(raw, *, yaml12=False):
    try:
        import yaml
    except ImportError as exc:
        raise CatalogError("Repository browsing needs PyYAML. Install requirements.txt using this app's Python.") from exc
    if len(raw) > MAX_FILE:
        raise CatalogError("File exceeds the 2 MB catalog limit.")
    class UniqueLoader(yaml.SafeLoader):
        pass
    if yaml12:
        # GitHub workflow keys such as "on" are strings, not YAML 1.1 booleans.
        UniqueLoader.yaml_implicit_resolvers = {
            key: [(tag, pattern) for tag, pattern in values if tag != "tag:yaml.org,2002:bool"]
            for key, values in UniqueLoader.yaml_implicit_resolvers.items()}
        UniqueLoader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$", re.I), list("tTfF"))
    def mapping(loader, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise CatalogError("YAML keys must be unique strings.")
            result[key] = loader.construct_object(value_node, deep=deep)
        return result
    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        # Reject aliases to prevent cycles and unexpected expansion in raw detail views.
        if any(isinstance(event, yaml.AliasEvent) for event in yaml.parse(raw)):
            raise CatalogError("YAML aliases are not supported by this catalog reader.")
        value = yaml.load(raw, Loader=UniqueLoader)
    except (yaml.YAMLError, UnicodeError, RecursionError) as exc:
        raise CatalogError("Invalid or unsupported YAML.") from exc
    if not isinstance(value, dict):
        raise CatalogError("Expected a YAML object.")
    return value


def state(value):
    return "Enabled" if value is True else "Disabled" if value is False else "Not specified"


# Rules deleted from the library whose copies in client workspaces the duplicate workflow's retire modes delete.
# Outside rules/sentinel, so the pipeline never reads it as a rule; the library's scripts/retired.py checks it in CI.
RETIRED = "rules/retired.yml"
GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def retired_rules(raw, library_ids):
    """{lower-case rule id: entry} from rules/retired.yml. Refuses a malformed list, a repeated id and an id a
    library rule still uses, as the library's own check does."""
    data = parse_yaml(raw)
    if data.get("version") != 1 or type(data.get("version")) is not int or not isinstance(data.get("retired"), list):
        raise CatalogError("Expected version: 1 and a retired list.")
    found = {}
    for entry in data["retired"]:
        rule_id = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(rule_id, str) or not GUID.fullmatch(rule_id.lower()):
            raise CatalogError("Each retired rule needs the deleted rule's GUID as its id.")
        rule_id = rule_id.lower()
        if rule_id in found: raise CatalogError("Retired rule listed twice: " + rule_id)
        if rule_id in library_ids: raise CatalogError("Retired rule is still in the library: " + rule_id)
        found[rule_id] = {field: str(entry.get(field) or "") for field in ("name", "path", "retired", "reason")}
        found[rule_id].update(id=rule_id, name=found[rule_id]["name"] or rule_id)
    return found


def catalog(files, source, revision, identity="Local folder", problems=()):
    rows = {"clients": [], "rules": []}
    issues = list(problems)
    if len(files) > MAX_FILES or sum(len(v) for v in files.values()) > MAX_TOTAL:
        raise CatalogError("Catalog exceeds its file count or total size limit.")
    # Missing dependencies must stop the load, not masquerade as invalid client files.
    parse_yaml(b"catalog: true")
    seen = set()
    for path, raw in sorted(files.items()):
        kind = category(path)
        if not kind:
            continue
        try:
            data = parse_yaml(raw)
            if kind == "clients":
                if data.get("version") != 1 or type(data.get("version")) is not int:
                    raise CatalogError("Unsupported workspace schema version; expected 1.")
                target, client = data.get("target"), data.get("client")
                for name in (target, client):
                    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or len(name) > 64:
                        raise CatalogError("Invalid client or target identifier.")
                if target in seen:
                    raise CatalogError("Duplicate target identifier: " + target)
                if type(data.get("enabled")) is not bool or not isinstance(data.get("azure"), dict):
                    raise CatalogError("Workspace needs an enabled boolean and Azure settings.")
                selections = data.get("rules")
                if not isinstance(selections, list):
                    raise CatalogError("Workspace rules must be a list.")
                paths = set()
                for selection in selections:
                    if not isinstance(selection, dict) or not isinstance(selection.get("path"), str) or category(selection["path"]) != "rules":
                        raise CatalogError("Invalid rule assignment path.")
                    if not isinstance(selection.get("overrides", {}), dict):
                        raise CatalogError("Rule overrides must be an object.")
                    if selection["path"] in paths:
                        raise CatalogError("Duplicate rule assignment: " + selection["path"])
                    paths.add(selection["path"])
                seen.add(target)
                rows[kind].append(dict(path=path, name=client, target=target,
                    workspace=str(data["azure"].get("workspace_name", "Not specified")),
                    state=state(data["enabled"]), assignments=selections, raw=data))
            else:
                name = data.get("name") or data.get("displayName")
                if not isinstance(name, str) or not name.strip() or not isinstance(data.get("id"), str):
                    raise CatalogError("Rule needs a name and string id.")
                rows[kind].append(dict(path=path, name=name, id=data["id"],
                    severity=str(data.get("severity", "Not specified")),
                    status=str(data.get("status", "Not specified")),
                    state=state(data.get("enabled")), raw=data))
        except CatalogError as exc:
            issues.append(path + ": " + str(exc))
    available = {r["path"] for r in rows["rules"]}
    for client in rows["clients"]:
        for assignment in client["assignments"]:
            if assignment["path"] not in available:
                issues.append(client["path"] + ": assigned rule unavailable: " + assignment["path"])
    retired = {}
    if RETIRED in files:
        try:
            retired = retired_rules(files[RETIRED], {r["id"].lower() for r in rows["rules"]})
        except CatalogError as exc:
            issues.append(RETIRED + ": " + str(exc))
    for kind in rows:
        rows[kind].sort(key=lambda r: (r["name"].casefold(), r["path"]))
    return dict(**rows, retired=retired, issues=issues, source=source, revision=revision, identity=identity,
                loaded_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"))


def load_local(folder):
    root = Path(folder).expanduser().resolve(strict=True)
    files, issues, total = {}, [], 0
    for sub in ("clients", "rules/sentinel"):
        base = root / sub
        if not base.is_dir():
            raise CatalogError("Choose the detection repository root containing clients and rules/sentinel.")
        if any(p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction()) for p in [base, *base.parents] if p != root and root in p.parents):
            raise CatalogError("Catalog directories cannot be symbolic links or junctions.")
        def walk_error(error):
            raise CatalogError("Cannot read a catalog directory: " + str(error))
        for directory, dirs, names in os.walk(base, followlinks=False, onerror=walk_error):
            for name in list(dirs):
                child = Path(directory) / name
                if child.is_symlink() or (hasattr(child, "is_junction") and child.is_junction()):
                    dirs.remove(name); issues.append(child.relative_to(root).as_posix() + ": linked directory skipped.")
            for name in sorted(names):
                path = Path(directory) / name
                rel = path.relative_to(root).as_posix()
                if not category(rel):
                    continue
                if path.is_symlink() or not path.resolve().is_relative_to(root):
                    issues.append(rel + ": linked file skipped."); continue
                with path.open("rb") as stream:
                    raw = stream.read(MAX_FILE + 1)
                if len(raw) > MAX_FILE:
                    issues.append(rel + ": file exceeds 2 MB limit."); continue
                files[rel] = raw; total += len(raw)
                if len(files) > MAX_FILES or total > MAX_TOTAL:
                    raise CatalogError("Catalog exceeds its file count or total size limit.")
    retired = root / RETIRED
    if retired.is_symlink() or (retired.exists() and not retired.resolve().is_relative_to(root)):
        issues.append(RETIRED + ": linked file skipped.")
    elif retired.is_file():
        with retired.open("rb") as stream:
            raw = stream.read(MAX_FILE + 1)
        if len(raw) > MAX_FILE: issues.append(RETIRED + ": file exceeds 2 MB limit.")
        else: files[RETIRED] = raw
    return catalog(files, str(root), "Local working files — may include unpublished changes", problems=issues)


class GitHubReader:
    """Temporary CLI authentication adapter. All network requests are explicit GETs."""
    def __init__(self, request=None, cache=None):
        """``cache``: a folder for fetched files, by default the app's own (blob_cache()) for every reader: the
        library view, Assign, Preview, Find duplicates and review submissions each read the whole library, and
        without the cache each read cost a request per file (about 1,650). ``cache=False`` reads without it."""
        self.request = request or self.get
        self.cache = blob_cache() if cache is None else (cache or None)

    @staticmethod
    def get(endpoint):
        executable = shutil.which("gh")
        if not executable:
            raise CatalogError("GitHub CLI is not installed. Use a local folder or install GitHub CLI and sign in.")
        try:
            result = subprocess.run([executable, "api", "--hostname", "github.com", "--method", "GET", endpoint],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise CatalogError("GitHub timed out. Refresh to try this read again.") from exc
        if result.returncode:
            limited = rate_limit_message(result.stderr, executable)
            if limited: raise CatalogError(limited)
            raise CatalogError("GitHub read failed. Check the signed-in account, repository name and organization access. "
                               "For a private repository, Not Found can mean no access. Run gh auth login if needed.")
        return json.loads(result.stdout)

    def load(self, repository, progress=None):
        """``progress(done, total)`` is called from worker threads as files arrive."""
        parse_yaml(b"catalog: true")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repository):
            raise CatalogError("Enter a repository as owner/name.")
        prefix = "repos/" + repository
        identity = self.request("user")["login"]
        try:
            meta = self.request(prefix)
        except CatalogError as exc:
            raise CatalogError("Signed in as " + identity + ". " + str(exc)) from exc
        branch = meta["default_branch"]
        commit = self.request(prefix + "/commits/" + quote(branch, safe=""))
        revision = commit["sha"]
        tree = self.request(prefix + "/git/trees/" + commit["commit"]["tree"]["sha"] + "?recursive=1")
        if tree.get("truncated"):
            raise CatalogError("GitHub returned an incomplete file tree. Use a local clone for this catalog.")
        paths = {entry["path"] for entry in tree["tree"]}
        if not {"clients", "rules/sentinel"}.issubset(paths):
            raise CatalogError("Repository must contain clients and rules/sentinel directories.")
        files, issues, total = {}, [], 0
        entries = [e for e in tree["tree"] if (category(e["path"]) or e["path"] == RETIRED) and e["type"] == "blob"]
        if len(entries) > MAX_FILES:
            raise CatalogError("Catalog exceeds the file count limit.")
        wanted = []
        for entry in entries:
            path = entry["path"]
            if entry.get("mode") not in ("100644", "100755"):
                issues.append(path + ": linked file skipped."); continue
            if entry.get("size", 0) > MAX_FILE:
                issues.append(path + ": file exceeds 2 MB limit."); continue
            wanted.append(entry)
        if sum(entry.get("size", 0) for entry in wanted) > MAX_TOTAL:
            raise CatalogError("Catalog exceeds its file size limit.")
        # Each blob not already cached is a separate CLI round trip; fetch them concurrently, then check in tree order.
        cache = self.cache
        fetched, lock = [0], threading.Lock()
        def cached(sha):
            if cache is None or not re.fullmatch(r"[0-9a-f]{40}", str(sha)): return None
            try: raw = (cache / sha[:2] / sha).read_bytes()
            except OSError: return None
            return raw if git_blob_sha(raw) == sha else None  # A damaged or edited copy is fetched again.
        def keep(sha, raw):
            if cache is None or git_blob_sha(raw) != sha: return
            try:
                folder = cache / sha[:2]; folder.mkdir(parents=True, exist_ok=True)
                temporary = folder / (sha + ".tmp" + str(threading.get_ident()))
                temporary.write_bytes(raw); os.replace(temporary, folder / sha)
            except OSError:
                pass  # The cache only saves requests; a read never fails because of it.
        def fetch(entry):
            raw = cached(entry["sha"])
            if raw is None:
                blob = self.request(prefix + "/git/blobs/" + entry["sha"])
                if blob.get("encoding") != "base64":
                    raise CatalogError("GitHub returned an unsupported blob encoding.")
                raw = base64.b64decode(blob["content"])
                keep(entry["sha"], raw)
            with lock:
                fetched[0] += 1; count = fetched[0]
            if progress: progress(count, len(wanted))
            return raw
        with ThreadPoolExecutor(max_workers=BLOB_WORKERS) as pool:
            blobs = list(pool.map(fetch, wanted))
        for entry, raw in zip(wanted, blobs):
            path = entry["path"]
            total += len(raw)
            if len(raw) > MAX_FILE or total > MAX_TOTAL:
                raise CatalogError("Catalog exceeds its file size limit.")
            files[path] = raw
        result = catalog(files, repository + " / " + branch, revision, identity, issues)
        result.update(repository=repository, repository_id=meta.get("id"),
                      private=meta.get("private"), can_push=meta.get("permissions", {}).get("push"),
                      base_branch=branch, tree_sha=commit["commit"]["tree"]["sha"],
                      files=files, entries={entry["path"]: entry for entry in tree["tree"]})
        return result
