# Security

## Reporting a vulnerability

Please report it privately: on GitHub, open the repository's **Security** tab and choose
**Report a vulnerability**. Don't open a public issue for it.

Say what you found, how to reproduce it, and what it lets someone do. You'll get an answer
within a week. Fixes go into the next release, and the advisory credits you unless you'd
rather it didn't.

Only the latest release gets security fixes.

## The security model

What Omnarius assumes, what it protects, and what it doesn't. If something here isn't
true of the code, that's a bug worth reporting.

### Where it runs

- **One organization, one server.** One Docker Compose stack (Postgres, the app, a mail
  worker, and Caddy in front) on a VM you control. It isn't built to host several
  organizations side by side.
- **The tech UI is for the LAN.** Caddy serves the web interface only to private
  addresses (LAN, VPN). It isn't meant to face the internet, and it hasn't been hardened
  as if it did.
- **The agent API can face the internet** (`/api/agent/*`), for laptops off site. See
  "Agents" below.
- **Only Caddy reaches the app.** The app trusts the client address and scheme Caddy
  forwards. Don't publish the app's port 8000. Behind another reverse proxy
  (`HELPDESK_TLS_MODE=proxy`), name that proxy in `HELPDESK_TRUSTED_PROXIES` and let
  only it reach port 80.

### People and roles

- **End users** have accounts so tickets and assets can name them. They don't use the tech
  pages.
- **Techs** work tickets and assets, and can reveal BitLocker keys with the vault passphrase.
- **Admins** also manage people, Settings, agents, the vault and Django admin.

Shared things (saved reports, recurring schedules, files on an asset) can be changed or
deleted only by whoever made them, or an admin.

### Signing in

- Passwords use Django's hashing and validators.
- Failed sign-ins are limited in the database (shared by every app worker): 5 per username
  and address, and 20 per address, in 15 minutes. After 30 failures for one username from
  anywhere, the admins get a ticket. Accounts are never locked outright, so nobody can
  lock someone else out.
- **Two-factor sign-in**: an authenticator app (TOTP, with one-time recovery codes) or Duo.
  Required for admins by default (`TWO_FACTOR_REQUIRED`). Each code works once, and wrong
  codes are limited and alerted on in the same way.
- A session is tied to the person's password and two-factor setup. When either changes (a
  password reset, a new or removed authenticator, another Duo setup), their other sessions
  end, including one waiting at the code step.
- Cookies are `Secure` and `HttpOnly` in production. CSRF protection is on. The CSP
  allows scripts from the site itself only (no inline script).

### Agents

- **Our agent** (Windows service, Linux) enrolls with a shared enrollment key. It then gets
  its own token, and only the token's hash is stored. An admin approves each new PC.
  Automatic approval of PCs already in Assets is **off by default**. It can be turned on
  for a rollout, but a PC's serial and UUID are only what the agent reports, so anyone with
  the enrollment key could claim such an asset while it's on.
- A re-enrollment of an approved PC always waits for an admin. A blocked PC can't enroll
  again.
- Reports are capped in size and shape. An agent can't write outside its own device's
  inventory.
- **Old Spiceworks agents** (only while moving from Spiceworks) speak a protocol with no
  secret after registration: a report names its PC by serial number. So `/dataloader/` is
  off unless `LEGACY_HOSTNAME` is set, and then accepts only private addresses
  (`HELPDESK_LEGACY_ALLOW` changes that). Their reports can't change an asset's name,
  serial or UUID, and are ignored once our agent is approved on that PC. One that turns up
  at a new public address is flagged. Replace them; don't expose them.

### Mail

- **Internal only (1.0).** Tickets are made from mail sent from your own domain, and the
  helpdesk sends mail only to addresses in it. Outside mail goes to Triage for a person to
  look at.
- **Sender check (`HELPDESK_MAIL_STAFF_AUTH=strict`, the default).** Mail counts as staff
  mail only if the mail system that delivered it proves it came from inside: on IMAP, the
  sender logged in to submit it (or, if you turn it on, your own DMARC pass); on Microsoft
  365, Exchange marks it as internal. A forged From goes to Triage.
- HTML mail is turned into text; nothing from a message is rendered as HTML. Attachments
  are capped (25 MB each, 50 and 100 MB per message).

### Files

- Attachments and asset files are stored outside the web root and served by the app after
  a permission check.
- Downloads are sent as `application/octet-stream` with `nosniff` and a sandboxing CSP,
  so a file can't run as a page on the site.
- A PDF is shown in the built-in viewer only if a check finds no active content
  (JavaScript, launch or submit actions, embedded files). Anything the check can't read
  counts as active, and such PDFs are download-only.

### BitLocker recovery keys (the vault)

- Agents encrypt recovery keys with the vault's RSA public key (RSA-OAEP, SHA-256) before
  sending them. The server never holds them in the clear.
- The private key is stored encrypted with AES-GCM, under a key derived from the vault
  passphrase with scrypt (N = 2^16). A database dump alone doesn't reveal recovery keys.
- A one-time recovery code (150 bits), shown once at creation, resets a forgotten
  passphrase.
- Every reveal is logged with who, when, from where and why.
- Wrong passphrases are limited (5 in 15 minutes per person).
- One person can reveal only so many different keys a day (Settings). Halfway there and
  at the limit, the admins get a ticket.

### License keys and settings

- License keys are masked on the page. Showing one in full is logged, and one person sees
  at most 30 different keys in full a day (the admins get a ticket at the limit).
- Secrets saved on the Settings page (mail client secret, Duo secret) are encrypted with a
  key derived from `HELPDESK_SECRET_KEY`. Keep that key safe, and back it up: without it,
  those settings can't be read.

### Not covered

- **A malicious admin, or anyone with shell or database access to the server.** They can
  read everything except BitLocker keys, and they can read those too once the passphrase
  is typed into a compromised server.
- **The old Spiceworks agent's own weaknesses.** It accepts any certificate and installs
  what the server tells it to.
- **HSTS is off by default**, so a broken certificate setup can't lock browsers out. Turn
  it on in Caddy once your certificates are settled.
- **Denial of service by a signed-in user**, beyond the caps above.
