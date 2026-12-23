# Playbook: sign-in alerts

How to work three alerts, each with its own hunt:

| Alert | Hunt |
|---|---|
| [Authentication Methods Changed for Privileged Account](#authentication-methods-changed-for-privileged-account) | **Authentication methods changed for privileged account** |
| [Password spray](#password-spray) | **Password spray** |
| [Unfamiliar sign-in properties](#unfamiliar-sign-in-properties) | **Unfamiliar sign-in properties** |

The hunts only read. The steps under [Contain](#contain) change the client's tenant: take them only as your agreement with
the client allows.

To start any of them, open **Query clients** > **Alerts** and select the alert. The clients that have it are ticked, and the
hunt is chosen with the accounts and addresses the alert names filled in. Select **Run hunt** and read the first query first.

**No data** means the client doesn't send those logs, so a quiet result proves nothing: say so in the ticket. Confirm with
people by phone or another known contact, not by email or chat from the account in question.

## Authentication Methods Changed for Privileged Account

**What it means.** Someone changed how an account with an "Admin" role signs in. An attacker who adds their own method
gets past MFA from then on, even after a password reset.

- **It fires on looking, too.** "User reviewed security info" raises it although nothing changed.
- **It doesn't always name the right account.** Microsoft's rule names who made the change and from where. When that is
  someone else, the changed account is only in **Target** in the first query. Add it to **Accounts** and run the hunt again.

| What you see in **Sign-in methods changed** | Verdict |
|---|---|
| Only **Looked or started** | Harmless. Close it |
| **Added** by the person, from a usual address, and they confirm a new phone or key | Expected. Close it |
| **Added** by the help desk with a ticket, and the person confirms they asked | Expected. Close it with the ticket number |
| **Added**, and nobody can confirm it | Suspicious. Escalate while you check |
| Any one of the signs below | Treat as an incident until it is explained |

**Signs of an attack:**

- The change came from an address first seen that day, another country, or a sign-in with a risk level.
- A method was added and an older one removed within minutes.
- The password was reset shortly before, or the person reported an MFA prompt they didn't ask for.
- The new method was then used only from the address that added it (**Methods used to sign in**).
- **Ways back in** shows a role, app secret, consent, device or policy change afterwards.

## Password spray

**What it means depends on who raised it.** Look at the alert's product:

| Raised by | Means |
|---|---|
| Microsoft Entra ID Protection, titled **Password Spray** | A password **was guessed**. Microsoft raises it only when the right password was used. Start at Contain for that account |
| A Sentinel rule, such as **Password spray attack against Microsoft Entra ID application** | Many accounts failed from one address. Whether a password worked is what the hunt finds out |

The Sentinel rule names only the address, so work in two rounds:

1. Run the hunt with the addresses. Every account in **Passwords that worked** with **FromSprayAddress** true has a password
   the attacker knows, whether or not MFA stopped them.
2. Put those accounts into **Accounts** and run it again. The later queries now show what was done with them.

| What you see | Verdict |
|---|---|
| The address is the client's own office or VPN, and people also sign in from it | Probably an old saved password. Find the device or app |
| Many accounts tried, none in **Passwords that worked** | Blocked. Block the address, and check **Every address that sprayed** for others |
| An account with **StoppedAfterPassword** only | The password is known. Reset it, even though MFA or a policy held |
| **SignedIn** above 0 from the address | Incident. Contain that account now |

Error 50053 is a lockout or a blocked address: it doesn't say whether the password was right. Attackers also spread a spray over
many addresses, which the Sentinel rule misses; **Sprays spread over many addresses** looks for that. Tick every client and run
the hunt with nothing filled in to see who else was sprayed.

## Unfamiliar sign-in properties

**What it means.** Entra ID saw a sign-in with a network, place, device or browser the account doesn't usually use. A new phone,
a trip or a VPN does that too, so most of these are harmless. The hunt compares the sign-in with the account's last 30 days.

| What you see | Verdict |
|---|---|
| Managed device the account has used before, or a network and country used on many days | The person. Close it |
| Only **Failed** | No password was confirmed. Check the address for a spray, then close it |
| New network, but the person confirms the trip, phone or VPN | Expected. Close it |
| **Password right, then stopped**, and the person says it wasn't them | The password is known. Reset it |
| **Signed in** from a new network and device, and the person can't confirm it | Incident. Contain it |

**Signs of an attack:**

- Interactive is **false** and the address is unknown: a stolen session may be in use, and MFA won't have been asked for.
- **One session in two places** shows two countries.
- **Risk found by Entra ID** also shows atypical travel, an anomalous token or leaked credentials for the account.
- A sign-in method, inbox rule or app consent appeared soon after.
- A phishing or malicious link alert came shortly before.

An account that is new, or was unused for a long time, has little history to compare with. Ask the person.

## Contain

Export the results first (**Save…**). For an admin, make sure that another working Global Administrator or emergency account
remains. Then, in this order:

1. Block sign-in and revoke sessions. A password reset alone can leave a stolen session working.
2. Remove sign-in methods and devices the person doesn't recognise, **before** giving them a new password.
3. Undo what the account changed: inbox rules, consents, app secrets, roles and policies.
4. Reset the password, have the person set up MFA again in person or on a verified call, and allow sign-in.
5. Block the attacker's addresses, if they aren't shared with real users.
6. Check what was opened and sent, and tell the client.
7. Tick every client and run the hunt with only **IP addresses** filled in, to see whether others were touched.

If someone else made the change to an admin's sign-in methods, contain **their** account too.

## Cut the noise

- **Authentication methods:** take "User reviewed security info" out of the client's rule. It changes nothing.
- **Password spray:** leave out the client's own office and VPN addresses once the old password is fixed.
- **Unfamiliar sign-ins:** turn on a risk-based Conditional Access policy, so people prove who they are with MFA and the risk
  closes itself. It needs Entra ID P2.

Count the effect across clients in **Rule tuning** before changing a rule.
