# Writing a hunt

A hunt is a saved set of KQL queries that **Query clients > Hunt** runs on every client at once. Each
hunt is one `.yml` file:

- Those that come with the app are in its `hunts` folder.
- Your own go in `desktop-data/hunts` (**My hunts folder** on the page opens it). To change one that
  comes with the app, copy it there; the copy is listed with "(mine)" after its name.

The app reads the folder again each time you open the page. A file it can't use is named on the page,
with the reason, and the others still work.

```yaml
name: Sign-ins from an address
description: Who signed in from the address, and what they did in Microsoft 365.
lookback: 7d
inputs:
  ips:
    label: IP addresses
    type: ip_list
    required: true
queries:
  - name: Sign-ins
    description: Successful ones matter most.
    techniques: [T1078]
    tables: [SigninLogs]
    query: |
      SigninLogs
      | where IPAddress in (ips)
      | summarize Attempts = count() by UserPrincipalName, IPAddress, ResultType
  - name: Microsoft 365 activity
    tables: [OfficeActivity]
    query: |
      OfficeActivity
      | where ClientIP has_any (ips)
      | summarize Events = count() by UserId, ClientIP, Operation
```

## Fields

| Field | What it holds |
|---|---|
| `name` | Required. Shown in the list of hunts. |
| `description` | What the hunt is for. |
| `lookback` | The time range it starts with: `1h`, `4h`, `24h`, `3d`, `7d`, `14d`, `30d` or `90d`. `7d` if left out. |
| `alerts` | Words in the titles of alerts the hunt is made for, such as `[inbox rule, MFA]`. **Alerts** offers the hunt when one is selected. Each is the start of a word in the title; one in capitals has to be the whole word. |
| `inputs` | What the analyst fills in. Each has a `label`, a `type`, and optionally `hint` and `required: true`. |
| `queries` | Required, 1 to 50. Each has a `name`, `tables` and `query`, and optionally `description`, `techniques` (MITRE ATT&CK) and `always`. |

**Input types:** `text`, `user` (a sign-in name), `ip`, `domain` and `hash`, or any of them with `_list`
for several values. Addresses written as reports write them (`1.2.3[.]4`, `hxxps://...`) are read as meant.

**Using an input:** write its name in the query as if it were defined with `let`. A single value is
text, so compare it with `=~` or `has`; a list is a dynamic array, so use `in (ips)` or `has_any (ips)`.
The app adds the `let` line itself and quotes the value, so nothing typed can change the query. A query
whose inputs are all left empty isn't run, unless it has `always: true`. Such a query has to work with nothing
filled in, for example `where array_length(accounts) == 0 or Actor in~ (accounts)`.

**Started from an alert:** inputs are filled in by their type: `user` with the alert's accounts, `ip` with its
addresses, `domain` with its domains and links, and `hash` with its file hashes. A `text` input named `alert`
gets the alert's title. Use the `_list` types: an input for one value is filled only if the alert names just one.

**Tables:** list every table the query reads. When a query finds nothing, the app checks whether the
client sent data to those tables in the time range, or in the last 30 days for `SecurityAlert` and
`SecurityIncident`, which get a row only when something is raised. If it didn't, the square says **No data** instead of 0, because the
client may be affected without the logs to show it.

**Tables some clients lack:** `union isfuzzy=true TableA, TableB` skips a missing table when at least one exists.

Queries only read. Put the time range in `lookback`, not in the query, so the analyst can change it.
