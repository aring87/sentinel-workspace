"""Contributor on the selected subscription, for the signed-in user only, assigned with their own role-assignment
rights (User Access Administrator, which a Global Administrator's "Access management for Azure resources" gives).

Onboarding deploys a subscription-scope Lighthouse delegation: that needs deployment rights, which User Access
Administrator alone lacks. Contributor adds them. The assignment is an ordinary role assignment with no expiry, so
each one this app creates is recorded in desktop-data/access/contributor.json until it is removed, and Connect
shows it and reminds the analyst to remove it."""
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .lighthouse_onboarding import Stop, guid, require
from .tenant_access import identity_token

ROLE = "Contributor"
ASSIGNERS = {"Owner", "User Access Administrator"}  # Roles that can create role assignments.
ALREADY = {"Owner", "Contributor"}                   # Roles that already include Contributor's rights.
PLAN_SECONDS = 900                                   # A reviewed plan must be applied within this.


def scope(workspace):
    return "/subscriptions/" + guid(workspace["subscription_id"], "subscription")


def records_path(data):
    return Path(data) / "access" / "contributor.json"


def load_records(data):
    """The Contributor assignments this app created and hasn't removed, newest last."""
    try: value = json.loads(records_path(data).read_text(encoding="utf-8"))
    except (OSError, ValueError): return []
    return [r for r in value if isinstance(r, dict) and r.get("assignment_id") and r.get("subscription_id")] \
        if isinstance(value, list) else []


def save_records(data, records):
    path = records_path(data); path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8"); temporary.replace(path)


def active(data, workspace=None, tenant=None):
    """The recorded assignments for ``workspace``'s subscription (or every one in ``tenant``, or all)."""
    found = load_records(data)
    if workspace:
        found = [r for r in found if r["subscription_id"].lower() == workspace["subscription_id"].lower()
                 and r["tenant_id"].lower() == workspace["tenant_id"].lower()]
    elif tenant:
        found = [r for r in found if r["tenant_id"].lower() == str(tenant).lower()]
    return found


def roles_on(session, workspace, principal):
    """The role names ``principal`` holds on the subscription, including those inherited from above it."""
    assignments = session.az("role", "assignment", "list", "--scope", scope(workspace), "--include-inherited",
                             "--assignee-object-id", principal, "--fill-principal-name", "false") or []
    return sorted({a.get("roleDefinitionName") for a in assignments if a.get("roleDefinitionName")})


def plan(session, workspace):
    """Check, read-only, what Activate Contributor would do: the signed-in account, its roles on the subscription,
    and whether an assignment is needed. Raises Stop when the account can't assign roles there."""
    require(workspace, "Select the client's workspace first.")
    identity, _ = identity_token(session, workspace["tenant_id"])  # The token itself is never kept.
    roles = roles_on(session, workspace, identity["principal"])
    held = sorted(set(roles) & ALREADY)
    if not held:
        require(set(roles) & ASSIGNERS,
                f"{identity['account']} can't assign roles on this subscription (roles here: {', '.join(roles) or 'none'}). "
                "Activate User Access Administrator first: in the client's Entra admin center, Properties > Access "
                "management for Azure resources, or through your JIT process.")
    return dict(identity, tenant_id=workspace["tenant_id"].lower(), subscription_id=workspace["subscription_id"].lower(),
                roles=roles, held=held, created=time.time())


def activate(session, reviewed, client, data):
    """Assign Contributor to the reviewed account on the reviewed subscription, and record it. Returns the record."""
    require(0 <= time.time() - reviewed["created"] < PLAN_SECONDS, "The check expired. Select Activate Contributor again.")
    require(not reviewed["held"], "This account already has " + " and ".join(reviewed["held"]) + " here.")
    workspace = dict(tenant_id=reviewed["tenant_id"], subscription_id=reviewed["subscription_id"])
    identity, _ = identity_token(session, reviewed["tenant_id"])
    require(identity["principal"] == reviewed["principal"], "The signed-in account changed. Check again.")
    result = session.az("role", "assignment", "create", "--assignee-object-id", reviewed["principal"],
                        "--assignee-principal-type", "User", "--role", ROLE, "--scope", scope(workspace)) or {}
    require(result.get("id") and result.get("principalId", "").lower() == reviewed["principal"],
            "Azure didn't confirm the role assignment.")
    record = dict(client=client, account=reviewed["account"], principal=reviewed["principal"],
                  tenant_id=reviewed["tenant_id"], subscription_id=reviewed["subscription_id"],
                  assignment_id=result["id"], created=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    save_records(data, load_records(data) + [record])
    return record


def remove(session, record, data):
    """Delete a Contributor assignment this app created, and forget it. One already gone counts as removed."""
    require(record.get("assignment_id", "").lower().startswith(scope(record).lower() + "/providers/microsoft.authorization/"),
            "That record doesn't name a role assignment on its subscription.")
    try:
        session.az("role", "assignment", "delete", "--ids", record["assignment_id"])
    except Stop as error:
        if "not found" not in str(error).lower() and "does not exist" not in str(error).lower(): raise
    save_records(data, [r for r in load_records(data) if r["assignment_id"] != record["assignment_id"]])
