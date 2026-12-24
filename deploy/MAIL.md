# Setting up mail

Omnarius reads one support mailbox: new email becomes tickets, replies land on their
ticket, and techs answer from the helpdesk (or from Outlook; those replies are picked up
too). Handled mail is filed into a folder, the way you'd do it by hand.

Everything here is set on **Admin → Settings**, Mail section. Anything you'd rather fix on
the server can go in `.env` as `HELPDESK_<NAME>` instead; it then shows on the page as
"set by the server" and can't be changed there.

## The two rules that don't bend

- **Mail is only ever sent to the internal domain.** A reply to anyone else is refused,
  whatever the ticket says. Outside mail still comes in: it waits in Triage, where a tech
  can make it a ticket, but it can't be answered from the helpdesk.
- **The internal domain is set once** (in the first-run wizard, or the first time you save
  it on the page). After that it can only be changed on the server:
  `docker compose exec app python manage.py setting mail_internal_domain example.com`.
  Only mail from this domain counts as staff.

## Pick a mail server

### Microsoft 365

1. **Entra ID → App registrations → New registration.** Single tenant, no redirect URI.
   Note the **Directory (tenant) ID** and **Application (client) ID**.
2. **Sign-in: a certificate (better) or a client secret.**
   - Certificate: make one on the server, upload only the public half to the app
     (Certificates & secrets → Certificates):
     ```sh
     cd /srv/helpdesk/secrets
     openssl req -x509 -newkey rsa:2048 -nodes -days 730 -subj "/CN=Omnarius mail" \
       -keyout graph-app.key -out graph-app.pem
     sudo chown 10001:$(id -gn) graph-app.* && sudo chmod 640 graph-app.*
     ```
     compose mounts `secrets/` read-only; the Settings page shows the certificate's
     thumbprint and expiry date. Put the expiry in your calendar.
   - Client secret: Certificates & secrets → New client secret, and paste the value into
     **Client secret** on the Settings page (it's stored encrypted). Secrets expire too.
   With both, the certificate is used.
3. **Limit the app to the support mailbox.** Without this the app could read every
   mailbox in the organisation. Use Exchange Online's RBAC for Applications
   (`Connect-ExchangeOnline` first; the object ID is the *Enterprise application's*, not
   the app registration's):
   ```powershell
   New-ServicePrincipal -AppId <client id> -ObjectId <enterprise app object id> -DisplayName "Omnarius"
   New-ManagementScope -Name "Omnarius mailbox" -RecipientRestrictionFilter "PrimarySmtpAddress -eq 'support@example.com'"
   New-ManagementRoleAssignment -App <client id> -Role "Application Mail.ReadWrite" -CustomResourceScope "Omnarius mailbox"
   New-ManagementRoleAssignment -App <client id> -Role "Application Mail.Send" -CustomResourceScope "Omnarius mailbox"
   Test-ServicePrincipalAuthorization -Identity <client id> -Resource support@example.com   # InScope: True
   ```
   Don't also grant Mail.ReadWrite / Mail.Send as API permissions in Entra: those apply to
   every mailbox and would undo the limit. Check with `Test-ServicePrincipalAuthorization`
   against someone else's mailbox: it must say InScope False.
4. On the Settings page: **Support mailbox address**, **Tenant ID**, **Application
   (client) ID**, and the client secret if you use one. **Save and test mail**: it signs in
   and counts the mailbox's folders, without reading or sending anything.

### Any other mail server (IMAP + SMTP)

Fill in the **IMAP + SMTP** section: server, port (993 = TLS from the start, otherwise
STARTTLS), login and password. SMTP defaults to the same server and login; 587 uses
STARTTLS, 465 TLS from the start. TLS is required. **Save and test mail** signs in to both
without reading or sending anything.

- Filing needs the server to support MOVE or UIDPLUS (almost all do).
- **Save a copy in Sent**: leave on, unless the server files sent mail itself (Gmail does,
  so there it would be saved twice).
- **Sent folder**: blank uses the folder the server marks as Sent.

## Staff check: strict or lenient

Anyone can put your domain in a From line. **Strict** (the default) counts internal mail
as staff only when your mail server shows the sender really signed in; anything else waits
in Triage as a possible forgery. **Lenient** counts it as staff unless a check failed.

- Microsoft 365: staff mail passes when Exchange marked it as sent inside the organisation.
- IMAP: staff mail passes when your own server recorded that the sender logged in to send
  (a `Received: ... with ESMTPSA` line it wrote). That trusts the server to let a logged-in
  user send only as their own address: mailcow does by default; plain Postfix needs
  `smtpd_sender_login_maps` plus a check on the From header. Tested on mailcow. Gmail /
  Google Workspace and Exchange over IMAP write different lines, so there staff mail lands
  in Triage under strict: safe, but check before going live.

**Check before you rely on it:**

```sh
docker compose exec app python manage.py mail_replay --days 30
```

It reads the mailbox (nothing is changed or sent) and shows what the rules would have done
with the last 30 days of mail, including any staff mail strict would hold and why.

## Going live

**Mail processing** has three settings:

- **Off**: nothing is read.
- **Shadow**: mail is read and Email → Log shows what *would* happen, but no tickets are
  made, nothing is moved or sent. Run this for a week and compare the log with what you'd
  have done by hand. **Live senders while in shadow mode** lets a few addresses (yours) go
  through for real meanwhile; empty it before going live.
- **Live**: tickets are made, mail is filed, replies go out.

Other settings in the Mail section:

- **Folder for handled mail** (default `Completed`): where mail goes once it's handled.
  On Microsoft 365 it must already exist; over IMAP it's made if it's missing.
- **File ticket emails**: when the ticket closes (the Inbox stays your open queue), or
  right away.
- **First run: look back (hours)**: how far back the very first poll reads. 0 = only mail
  from now on; older mail is left for you.
- **Check for mail every (seconds)**: at least 10.

## Changing the mailbox later

Pointing the settings at a different mailbox (address, server, or IMAP login) starts over
there: the first poll reads the new mailbox from now (plus the look-back hours). Mail from
the old mailbox that wasn't finished with (in Triage, failed, or not yet filed) is set
aside as Ignored, with a note, because its IDs mean nothing in the new mailbox. It's
still in the old mailbox.

## When something's wrong

- **Save and test mail** says what failed to sign in.
- The Email page shows the last poll's error, and failed messages under Email → Log with
  a Retry button.
- The worker log says when it isn't polling and why:
  `docker compose logs --since 10m worker`.
- A password or secret saved on the page that reads "can't be read": the server's
  `HELPDESK_SECRET_KEY` changed. Enter it again.
