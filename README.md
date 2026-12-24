# Omnarius

[![Tests](https://github.com/Altered-Reality-io/Omnarius/actions/workflows/tests.yml/badge.svg)](https://github.com/Altered-Reality-io/Omnarius/actions/workflows/tests.yml)
[![License: AGPL v3](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)

A self-hosted helpdesk and asset inventory for a small IT team. It began as a replacement
for on-prem Spiceworks, and it can bring your old Spiceworks data (tickets, assets and agents across.).

Django and Postgres, in one Docker Compose stack on one small VM.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/queue-dark.webp">
  <img src="docs/screenshots/queue.webp" alt="The ticket queue: open tickets with status, assignee and category">
</picture>

<table>
  <tr>
    <td><a href="docs/screenshots/ticket.webp"><img src="docs/screenshots/ticket.webp" alt="A ticket: the conversation, an internal note box, and the requester and linked assets beside it"></a></td>
    <td><a href="docs/screenshots/asset.webp"><img src="docs/screenshots/asset.webp" alt="A laptop: specs, attached dock and monitor, BitLocker health and its encrypted recovery key"></a></td>
  </tr>
  <tr>
    <td><a href="docs/screenshots/assets.webp"><img src="docs/screenshots/assets.webp" alt="The asset list, filtered by type, status and location"></a></td>
    <td><a href="docs/screenshots/reports.webp"><img src="docs/screenshots/reports.webp" alt="Reports: Windows support, disk space, drive health, security posture, lifecycle and more"></a></td>
  </tr>
  <tr>
    <td><a href="docs/screenshots/labels.webp"><img src="docs/screenshots/labels.webp" alt="QR asset labels on a Letter sheet: scan one with a phone to open that asset"></a></td>
    <td><a href="docs/screenshots/agents.webp"><img src="docs/screenshots/agents.webp" alt="Agents: a new PC waiting for approval, and the PCs reporting in"></a></td>
  </tr>
  <tr>
    <td><a href="docs/screenshots/ticket-dark.webp"><img src="docs/screenshots/ticket-dark.webp" alt="A ticket in dark mode"></a></td>
    <td><a href="docs/screenshots/queue-dark.webp"><img src="docs/screenshots/queue-dark.webp" alt="The queue in dark mode"></a></td>
  </tr>
</table>

<sub>All from the made-up clinic in <code>load_demo</code> (see <a href="#getting-started">Getting started</a>).</sub>

## What it does

**Tickets**
- A queue with views (mine, open, waiting, unassigned...), priorities, categories and
  assignees.
- Sub-tickets, and closing them together.
- Public replies and internal notes. Notes take attachments and pasted screenshots
  (emails to users don't carry attachments).
- Attachments open in a built-in viewer (images, PDFs).
- Recurring tickets on a schedule, optionally one per asset.
- Tickets from email, and replies by email that thread back onto the ticket.

**Email** (Microsoft 365 through Graph, or any IMAP + SMTP server)
- A Triage page for mail that needs a person, and rules for the rest (bounces, automatic
  replies, alerts). Rules can match on text or a regex.
- Internal only in 1.0: tickets come from your own domain's mail, and replies go only to
  it. Staff mail must prove it really came from inside before it makes a ticket.

**Assets and people**
- Devices with disks, network adapters, installed software, health, updates and restarts.
- Custom fields, sites, statuses, files and notes, and bulk edits.
- Import from CSV or Excel.
- QR labels to stick on each device, on a Letter sheet or a label printer: scan one with
  a phone to open that asset. And a printable one-page sheet per asset.
- People, and what each one has.
- Software licenses: seats, which PCs use them, and which ones need a look. Keys are
  masked and logged when shown.

**Agents**
- A Windows agent (MSI, runs as a service) and a Linux agent report inventory. Each PC
  has its own token, and an admin approves new PCs.
- Omnarius agents talk to the server over HTTPS only.
- Old Spiceworks agents can keep reporting while you replace them.

**BitLocker vault**
- Agents send BitLocker recovery keys encrypted to the vault's public key. Revealing one
  takes the vault passphrase and a reason.
- Every reveal is logged, there's a daily limit per person, and the admins hear about
  unusual use.

**Reports**
- Built-in reports, and a custom report builder (filters, columns, sorting).
- Export to Excel or PDF.

**Sign-in and admin**
- Two-factor sign-in (authenticator app or Duo), required for admins by default.
- Sign-in rate limiting, and roles (end user, tech, admin).
- A first-run setup page and a Settings page, so `.env` stays small.

## Getting started

You need a Linux VM with Docker. The full walk-through is [deploy/README.md](deploy/README.md):
DNS, certificates (Cloudflare DNS, Let's Encrypt, your own, Caddy's internal CA, or
behind your own reverse proxy), backups and upgrades. In short:

```sh
git clone --branch v1.0.0 <this repository> /srv/helpdesk && cd /srv/helpdesk
cp deploy/env.example .env && chmod 600 .env    # secret key, DB password, hostname, certificate mode;
                                                # OMNARIUS_VERSION=1.0.0 to match the checkout
docker compose pull && docker compose up -d     # ready-made images (or: docker compose up -d --build)
docker compose logs app | grep -A4 "set up yet" # the one-time setup code
```

Then open `https://<your hostname>/setup/`, enter the code, and make the first admin.
Mail, agents and everything else are set up from there, on the Settings page.

**Just looking?** On a new install, `docker compose exec app python manage.py load_demo`
fills it with a made-up clinic: people, assets with their software, a few months of
tickets, licenses, agents, recurring tickets, and a BitLocker vault with keys to reveal
(it prints the vault passphrase once). It only runs on an install with no
tickets or assets, so it can't mix with real data. Start over with a fresh database when
you're done (`docker compose down -v` deletes everything).

- Mail: [deploy/MAIL.md](deploy/MAIL.md) (Microsoft 365, or IMAP + SMTP servers)
- Windows agent: [agent/README.md](agent/README.md)
- Linux agent: [agent-linux/README.md](agent-linux/README.md)

## Moving from Spiceworks

Copy `spiceworks_prod.db` and the `data/uploads` folder off the old server (stop the
Spiceworks service first, so the database is consistent), then run the importer.
[deploy/README.md](deploy/README.md) step 5 has the exact commands.

- The source database is opened read-only, and the import can be run again: rows match on
  their Spiceworks id, so a second run updates instead of duplicating.
- It brings over people, assets (with Spiceworks' hand-edited values), tickets with their
  replies, notes and time, licenses and the PCs they're on, and device files (warranty
  documents, BitLocker recovery keys).
- Spiceworks stored local times: pass `--source-tz` if the old server wasn't in
  `HELPDESK_TIME_ZONE`.
- If the copy came off a running server, it has `-wal`/`-shm` files: copy all three
  together, then run `sqlite3 copy.db "PRAGMA wal_checkpoint(TRUNCATE); PRAGMA journal_mode=DELETE;"`
  on the copy before importing.

The old agents keep reporting once their server name points at Omnarius. Keep them on the
LAN or VPN, and replace them with the Omnarius agent ([SECURITY.md](SECURITY.md) says why).

## Roadmap

1.0 is for **one organization's own IT team**: one server, one mailbox, staff as the
requesters.

Not in 1.0:
- Tickets from outside the organization (planned for 1.1, opt-in, with a person approving
  each new requester).
- Several client organizations in one install.
- An end-user portal: people send email.
- SNMP printers.
- Sign in with Microsoft/SSO.

## Security

[SECURITY.md](SECURITY.md) has how to report a vulnerability, and the security model: what
faces the network, how sign-in, agents, mail and the BitLocker vault are protected, and
what isn't covered.

## How this was built

I started making Omnarius as a project to replace our on-prem Spiceworks install.  Spiceworks had run in the org, well before my time, and had a ton of historical and present data.  In 2019 Ziff Davis bought Spiceworks, and the on-prem version was later retired in favour of their cloud help desk.  We did not want to move to the cloud with our data, so I decided to start working on my own "replacement".  Yes I used Claude to help me write some of the code, do testing, and reviews.  It was all under my direction.  I used OpenAI's Codex, and Google's Antigravity (Gemini Neon) to help review it and fix issues.  Every change has tests, run against both Postgres and SQLite.  We are currently using and running this in production at the office it was built for.

Treat it like any young project: read [SECURITY.md](SECURITY.md),
keep backups, and report what you find.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md): setting up a development copy, running the tests, and how the code is written.

## License

Copyright (C) 2026 wangel.

Omnarius is free software: you can redistribute it and/or modify it under the terms of
the GNU Affero General Public License as published by the Free Software Foundation,
either version 3 of the License, or (at your option) any later version. See `LICENSE`.

In short: you may use, change and self-host it, also commercially. If you give it to
others, or let people use a changed version over a network, you must offer them the
source of your version under the same license. The version in the sidebar links to this
repository; on a changed version, set `HELPDESK_REPO_URL` to where your source is.
