# Playbook: A potentially malicious URL click was detected

How to work this alert with the hunt **Malicious URL click**. The hunt only reads. The steps under **Contain** change the
client's tenant: take them only as your agreement with the client allows.

## What the alert means

It comes from Defender for Office 365. Someone protected by Safe Links clicked a link that Microsoft calls malicious, or
that it called malicious up to 48 hours later.

- **It doesn't say that the person reached the site.** Safe Links may have blocked the click.
- **It is one alert for each person and email.** Others may have the same link in their mailbox and not have clicked yet.
- **A click that was let through may have no verdict**, because the link wasn't known to be bad at the time.

The hunt also takes **A user clicked through to a potentially malicious URL**. That one is worse: the person saw the
warning and went on.

## Run it

1. **Query clients** > **Alerts**: select the alert. The clients that have it are ticked, and the hunt is chosen with the
   accounts and domains filled in.
2. Check **Domains**. Take out shared sites that anyone may use, such as sharepoint.com, google.com or a mailing service, and
   safelinks.protection.outlook.com. Otherwise the results list everyone who uses them. If that leaves it empty, the
   queries about the accounts still run.
3. Select **Run hunt**. It reads 14 days, so that an address that is new for the person stands out.
4. If the link was bad, tick every client and run it again with only **Domains** filled in, to find others who got it.

## Decide

Read **Clicks on the link** first and note the time of the click. What matters is what happened after it.

| What you see | Verdict |
|---|---|
| Every click blocked, nobody continued, and no device connected to the site | No harm done. Remove the email, then close |
| The link is a known, legitimate site, and nothing below fits | Likely a false positive. Report it to Microsoft, then close |
| Reached, but nothing new in sign-ins, mailbox or device | Ask the person what they saw and typed. If they typed a password or can't say, contain |
| Any one of the signs below | Treat as an incident |

**Signs that it worked**, all after the click:

- A successful sign-in from a new address or country, or with a device code. MFA doesn't rule this out: many phishing
  pages pass the MFA prompt on and steal the session.
- A new sign-in method, registered device or app consent that the person didn't make.
- A new inbox rule, forwarding, or the same email sent on to many people.
- A file downloaded from the site, or a script started from the browser or the Run box.

**No data** isn't a clear result. Without **UrlClickEvents** and the email logs you can't tell from here whether the click
was blocked: open the alert in the client's Defender portal, and say so in the ticket.

## Contain

Export the results first (**Save…**). Call the person on a known number, not by email or chat: an attacker may be reading it.

1. **If the account may be used by someone else:** reset the password, then revoke all sessions. A password reset
   alone can leave a stolen session working.
2. Remove sign-in methods, devices and app consents that the person doesn't recognise, and inbox rules and forwarding.
3. **If something was downloaded or run:** isolate the device, and search the file's hash on every client with the hunt
   **IP, domain and file hash sweep**.
4. Remove the email from every mailbox in **Emails with the link**, and block the URL and the sender.
5. Do the same for everyone else whose click has **Reached**, and for a colleague's account that sent it.
6. Take the attacker's addresses from **Sign-ins by address** and run the sweep with them on every client.
