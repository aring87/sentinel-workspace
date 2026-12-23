# Playbook: New User Assigned to Privileged Role

How to work this alert with the hunt **New user assigned to privileged role**. The hunt only reads. The steps under
**Contain** change the client's tenant: take them only as your agreement with the client allows.

## What the alert means

Microsoft's rule fires when a user or app gets an Entra ID role with "Admin" in its name that it didn't get in the
14 days before. It names who got the role, who gave it and the address it was given from.

- **It also fires on PIM activations.** An admin who activates an eligible role for the first time in two weeks raises it.
- **It misses** roles given to a group, and roles without "Admin" in the name, such as Security Operator. The hunt's
  first query shows both.

If the client's rule was changed from Microsoft's, check its query first.

## Run it

1. **Query clients** > **Alerts**: select **New User Assigned to Privileged Role**. The clients that have it are ticked, and
   the hunt is chosen with the accounts and addresses filled in.
2. Select **Run hunt**. It reads 30 days, so what is normal for the accounts shows too.
3. If an app gave the role, add the person behind it to **Accounts** once you know who that is.

## Decide

Read **Roles given and how** first. Note the time, **How**, **Actor** and **ActorIP**: the other queries are read against them.

| What you see | Verdict |
|---|---|
| PIM activation by the person's own account, with a reason, from an address and device they use | Expected. Close it |
| Given by an admin who gives roles most weeks, from a usual address, and a ticket or the client confirms it | Expected. Close it with the ticket number |
| Given outside PIM at a client that uses PIM, but by a known admin | Against policy, not yet an attack. Confirm with the client |
| Tier 0 role, and nobody can confirm it | Suspicious. Escalate while you check |
| Any one of the signs below | Treat as an incident until it is explained |

**Signs of an attack:**

- The account was created, invited or enabled shortly before it got the role.
- Who gave the role signed in from a new address or country, without MFA, or with a risk level, just before.
- Either account's MFA or password changed close to the time the role was given.
- **Ways back in** shows an app secret, a consent, a federation or Conditional Access change, or a removed admin afterwards.
- The same address gave roles, or signed in, at clients that have nothing to do with each other, and it isn't your own
  team's office or VPN.
- An unknown app gave the role.

Confirm by phone or another known contact, not by email or chat from the account in question: an attacker who has it will
say yes. A quiet result isn't proof. **No data** means the client doesn't send those logs, so say so in the ticket.

## Contain

In this order, so that the attacker can't undo it. Export the results first (**Save…**), and make sure that another working
Global Administrator or emergency account remains.

1. Block sign-in and revoke sessions for the account that got the role **and for whoever gave it**. Theirs is probably the
   account that was taken over first, and while it works it can give the role again.
2. Remove the role, including an eligible assignment in PIM.
3. Undo everything in **Ways back in**: secrets, consents, owners, policies and federation. Resetting a password doesn't
   remove any of them.
4. Reset both passwords, and remove sign-in methods the people don't recognise.
5. Check **Azure access and changes** and **Mailbox and Exchange changes** for what was reached.
6. Tick every client and run the hunt with only **IP addresses** filled in, to see whether others were touched.

## Cut the noise

If most of these alerts are PIM activations, Microsoft's rule has the filter ready as a comment:
`where Initiator != "MS-PIM" and Initiator != "MS-PIM-Fairfax"`. It also hides roles assigned through PIM, so
turn on Microsoft's **User Assigned New Privileged Role** as well: it covers those and leaves out activations. Count the
effect across clients in **Rule tuning** before changing the rule.
