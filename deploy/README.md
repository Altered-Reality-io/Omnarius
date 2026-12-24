# Deploying the helpdesk

One small Linux VM running Docker Compose: `db` (Postgres 18), `app` (Django +
gunicorn), `worker` (support-mailbox poller), `proxy` (Caddy: HTTPS, and which
paths face the internet).

Rehearse the whole thing on a throwaway VM before the real one.

## 1. The VM

- Debian 13, 2 vCPU, 4 GB RAM, 40 GB disk (plenty for ~60 PCs), static IP.
- DNS: `HELPDESK_HOSTNAME` (e.g. helpdesk.example.com) points at it in the **internal** DNS only.
  Nothing is forwarded from the internet. In AD DNS make a zone named exactly
  `helpdesk.example.com` (A record at the zone root → the VM), not an `example.com` zone, which
  would hide every other public example.com record from the office.
  While the old Spiceworks agents still run, the name they call (your Spiceworks server's) moves here too:
  that DNS change *is* the cutover for them.
- Docker Engine + the compose plugin from Docker's own apt repository
  (docs.docker.com → Install → Debian), and `git` (`sudo apt install git`) to fetch the code.
  Nothing else is installed on the VM. (Installed from the DVD image? Then apt may only know
  the DVD: add the network mirror first, or apt can't find any of this.)

## 2. Files on the VM

```
/srv/helpdesk/            the repo, at a release tag: git clone --branch v1.0.0 <repository> /srv/helpdesk
/srv/helpdesk/.env        from deploy/env.example, chmod 600
/srv/helpdesk/secrets/    graph-app.pem + graph-app.key, if Microsoft 365 mail signs in with a certificate (deploy/MAIL.md)
/srv/helpdesk/deploy/certs/  only if you use your own certificate
/srv/helpdesk-backups/    nightly backups (copy these off the VM too)
```

The app runs as uid 10001 inside the containers, so `secrets/` must be readable by that uid
(a 700 directory owned by your login user gives the worker "Permission denied"; never 777):

    sudo chown -R 10001:$(id -gn) secrets && sudo chmod 750 secrets && sudo chmod 640 secrets/*

Fill in `.env`: a new `HELPDESK_SECRET_KEY` and `HELPDESK_DB_PASSWORD`, the
hostnames and the certificate settings below. That's all the server needs; everything else is set in the
browser (step 3). Keep a copy of the secret key: settings saved in the browser are
encrypted with it.

**Certificates (`HELPDESK_TLS_MODE`):** our agent checks the certificate the normal Windows
way, so use one the PCs trust (or pin it in the MSI with `CertSha256`). Pick one:

| Mode | What it does | Needs |
|---|---|---|
| `cloudflare` | Let's Encrypt, validated over DNS through Cloudflare. Nothing is exposed to the internet. This is about certificates only: traffic never goes through Cloudflare. | `HELPDESK_TLS` (email), `CF_API_TOKEN`; your domain's DNS at Cloudflare |
| `acme` | Let's Encrypt the usual way | ports 80 and 443 reachable from the internet, `HELPDESK_TLS` |
| `internal` | Caddy's own certificate authority (the default) | PCs trusting Caddy's root, or `CertSha256` in the MSI |
| `files` | your certificate, e.g. from an internal CA | `deploy/certs/cert.pem` + `key.pem` |
| `proxy` | plain HTTP on port 80; your reverse proxy does HTTPS | `HELPDESK_TRUSTED_PROXIES` = the proxy's address |

Left blank, it's `cloudflare` when `CF_API_TOKEN` is set, `files` when `deploy/certs/cert.pem`
exists, and otherwise `internal`. `docker compose logs proxy` says which mode it picked, and if
something is missing it says what.

*cloudflare:* the token is from Cloudflare → My Profile → API Tokens → Create Token → "Edit
zone DNS" template, Zone Resources = *Specific zone: your domain* only (Zone:Read + DNS:Edit).
Caddy creates the `_acme-challenge` TXT record, gets the certificate, deletes the record, and
renews about 30 days before expiry. The VM needs outbound HTTPS (Cloudflare API, Let's
Encrypt) and outbound DNS to 1.1.1.1. Watch `docker compose logs -f proxy` for "certificate
obtained successfully".

*proxy:* the UI is still LAN-only, judged by the client address your proxy forwards in
`X-Forwarded-For`. Caddy believes that header only from `HELPDESK_TRUSTED_PROXIES`, which
proxy mode requires: name your proxy exactly. (`private_ranges` trusts every private address,
so any PC on the LAN could claim to be any other: it skews sign-in limits and logs.) Keep
the helpdesk's port 80 reachable only from that proxy.

**What faces where.** The tech UI is LAN-only and isn't meant to face the internet. The
agent API (`/api/agent/*`) can: our agent checks the server's certificate, has its own
token, and an admin approves each PC (or turns on automatic approval in Settings).

**Old Spiceworks agents** (only if you're moving from Spiceworks): set `LEGACY_HOSTNAME` to
the name they report to. Caddy then serves their endpoint (`/dataloader/`) on port 62443,
with its own certificate (they accept any). Leave it blank and that endpoint is off.

Treat them as a bridge while you replace them with our agent, and keep them on the LAN or
VPN. Their protocol has no secret after registration: a report says only which PC it's from
(its serial number), so anyone who can reach `/dataloader/` and knows a serial can post
inventory as that PC. So by default it's accepted only from private addresses;
`HELPDESK_LEGACY_ALLOW` narrows that to your own ranges, or opens it with `any` (not advised).
Even then a report can't rename an asset or change its serial or UUID, a PC that has our
agent approved ignores them, and an agent that turns up at a new public address is flagged
on the Agents page. The old agent also accepts any certificate and installs whatever MSI a
server tells it to, so one reporting over the internet is a risk to the PC itself.

## 3. Start it

Two ways to get the images. Either works, and you can switch later:

- **Ready-made** (simplest): set `OMNARIUS_VERSION` in `.env` to the release you checked
  out (`1.0.0`), then `docker compose pull`. The images come from GitHub's container
  registry, for amd64 and arm64.
- **Built here** from the checkout: `docker compose up -d --build` instead. Takes a few
  minutes; use it if you change the code or run a fork.

```sh
cd /srv/helpdesk
docker compose pull && docker compose up -d     # or: docker compose up -d --build
docker compose ps                          # all four should be running/healthy
docker compose logs app | grep -A4 "set up yet"   # the one-time setup code
```

Then in the browser: open the site, enter the setup code, and make the first admin
(plus the organisation name and internal domain). Admins need two-factor sign-in by
default, so you set that up next (an authenticator app; save the recovery codes). Then
**Done** takes you to Admin → Settings: fill in the Mail section and use **Save and test
mail**; mail stays off until you switch it on there. The code is printed only while there's no admin; a restart makes a new one
(or `docker compose exec app python manage.py setup_code`). If every admin is ever
deactivated or deleted, the same code (after a restart) reopens /setup/ to make a new
admin: that's the way back in, and why the app log is for admins only. Settings in `.env` win
over the page and show there as "set by the server".

Then: set your name and signature under My settings, and
**create the BitLocker vault** (Admin → BitLocker vault). Put the passphrase
and the recovery code in your password manager straight away. Nothing else has a copy.

## 4. If you ever forward ports to it

The plan is internal only (step 1). If 443 is ever forwarded from the internet, check
from outside the office (phone hotspot):

- `https://<hostname>/` must say **"Not available from outside the office"** (403).
- `https://<hostname>/api/agent/v1/...` must reach the app (a 4xx JSON error is fine).

If the UI loads from outside, Docker is hiding the real client address from Caddy
(it then looks like a private address). Fix that before going further: set
`"userland-proxy": false` in `/etc/docker/daemon.json` and restart Docker, then recheck.
On the firewall forward only 443 (plus 62443 while Spiceworks agents remain).

## 5. Import Spiceworks (cutover day)

Copy `spiceworks_prod.db` and the `data/uploads` folder from the Spiceworks server
to the VM, then:

```sh
docker compose run --rm -v /srv/sw/spiceworks_prod.db:/import/sw.db:ro -v /srv/sw/uploads:/import/uploads:ro \
  app python manage.py import_spiceworks /import/sw.db --uploads /import/uploads --dry-run
# looks right? run it again without --dry-run
```

Upgrading an install that was imported before license keys were linked to PCs (before the
Licenses page showed "On PCs")? Link them without touching anything else:

```sh
docker compose run --rm -v /srv/sw/spiceworks_prod.db:/import/sw.db:ro \
  app python manage.py import_spiceworks /import/sw.db --license-pcs-only
```

Stop the Spiceworks service before copying, so the database is consistent. A copy of the live
database is in SQLite's WAL mode and the importer refuses it; convert the copy first (if a
`spiceworks_prod.db-wal` came along, keep it next to the .db for this):

```sh
sudo apt install sqlite3
sqlite3 /srv/sw/spiceworks_prod.db "PRAGMA journal_mode=DELETE;"    # prints: delete
```

Then point the Spiceworks server's name at the VM; the old agents re-register on their own.

## 6. Backups

```sh
sudo cp deploy/helpdesk-backup.service deploy/helpdesk-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now helpdesk-backup.timer
sudo systemctl start helpdesk-backup.service && journalctl -u helpdesk-backup -n 5   # test it once
```

Nightly at 02:30 the backup saves a database dump and the uploaded files (attachments,
asset files) to `/srv/helpdesk-backups`, kept 14 days. Set `BACKUP_COPY_TO` in the service
to copy them somewhere off the VM too, such as a mounted share: a backup on the same disk
dies with it, and a VM snapshot isn't a backup.

Settings shows when the last backup ran. If backups have run before but not for three
days, admins get a warning at the top of every page.

**Keep these somewhere else, too.** They aren't in the nightly backup, on purpose: the
backup shouldn't be enough on its own to read your secrets.

| What | Why you need it | Where to keep it |
|---|---|---|
| `/srv/helpdesk/.env` | `HELPDESK_SECRET_KEY` decrypts the secrets saved on the Settings page (mail, Duo). Without it, restored servers ask for them again. | password manager |
| `/srv/helpdesk/secrets/` | the Microsoft 365 certificate, if mail signs in with one | password manager, or make a new one |
| `/srv/helpdesk/deploy/certs/` | your own TLS certificate, if you use `files` mode | wherever you got it |
| vault passphrase and recovery code | the only way to read BitLocker keys. The dump holds them encrypted. | password manager **and** paper, apart from the server |

### Restoring on the same server

```sh
scripts/restore.sh /srv/helpdesk-backups/db-YYYYMMDD-HHMMSS.dump /srv/helpdesk-backups/media-YYYYMMDD-HHMMSS.tgz
```

It checks both files first, then backs up the current state to `pre-restore-<time>/`. The
database restore is all-or-nothing: if it fails, the database is as it was. The current
uploaded files are moved to `.restore-old-<time>` in the media volume, not deleted. Remove
that once you're happy.

Only one backup or restore runs at a time; a second one started meanwhile stops with a
message. If a restore fails, the app stays stopped: fix the cause (disk space, say) and run
the same restore command again.

### Restoring on a new server (the old one is gone)

1. Set up the VM as in steps 1 and 2. Put back **the same `.env`** (and `secrets/`,
   `deploy/certs/` if you had them), and check out the same version as the backup or newer.
2. `docker compose pull && docker compose up -d` (or `up -d --build`). It starts empty. Ignore the setup code: the restore
   brings back your admins.
3. Copy the two backup files over, and run `scripts/restore.sh` with them as above.
4. Sign in, check a ticket with an attachment, and reveal one BitLocker key with the
   vault passphrase.
5. Set up the backup timer again (the commands at the top of this step).

Migrations run as the app starts, so a backup from an older version restores into newer
code. The other way round (a newer backup into older code) isn't supported.

With a different `.env` the restore still works, but secrets saved on the Settings page
can't be read. Settings marks them: enter them again.

**Test a restore once** before you rely on it, on a spare VM.

Files left behind by an import that failed (or anything else no row points at):
`docker compose exec app python manage.py cleanup_media --orphans` lists them, add
`--delete` to remove them.

## 7. Email-in

See [MAIL.md](MAIL.md): Microsoft 365 or any IMAP/SMTP server, the staff check, and
going from shadow to live. All of it is on Admin → Settings; the worker picks up changes
within a minute, no restart needed.

## Upgrades and rollback

Read the release notes first. Then, with ready-made images:

```sh
cd /srv/helpdesk
scripts/backup.sh                  # always, before an upgrade
git fetch --tags && git checkout v1.1.0      # the compose file, Caddyfile and scripts of that release
sed -i 's/^OMNARIUS_VERSION=.*/OMNARIUS_VERSION=1.1.0/' .env
docker compose pull && docker compose up -d  # migrations run when app starts
```

Building here instead: the same `git checkout`, then `docker compose up -d --build`.

Keep the checkout and `OMNARIUS_VERSION` on the same release: a newer compose file or
Caddyfile may need the newer images. (`latest` follows the newest release; `edge` is the
main branch, for testing only.)

Rollback: check out the previous tag, put `OMNARIUS_VERSION` back, and `docker compose
pull && docker compose up -d` (or `up -d --build`). If the new version changed the
database, restore the backup you just took.

## Everyday commands

```sh
docker compose logs -f app worker proxy
docker compose restart worker
docker compose exec app python manage.py shell
docker compose exec db psql -U helpdesk
```

## Two-factor sign-in

Admins sign in with a code from an authenticator app (Duo Mobile, Microsoft Authenticator...)
after their password, and set it up the first time they sign in. Who needs it is on
Admin -> Settings ("Two-factor sign-in required for"); anyone else can turn it on in My settings.

Lost phone: sign in with one of the recovery codes shown at setup. Without those, another admin
resets it (Django admin -> Users -> tick the person -> "Reset two-factor sign-in"). If no admin
can sign in:

```sh
docker compose exec app python manage.py reset_2fa <username>
```

**Duo** (optional): in the Duo Admin Panel add a "Web SDK" application, and put its API hostname,
client ID and client secret in Admin -> Settings -> Duo. Those who need two-factor then sign in
through Duo's page instead, and are enrolled in Duo. The server must reach `https://api-....duosecurity.com`.
If Duo is down, an authenticator app set up as a backup (or a recovery code) still works; if
nobody has one, set `HELPDESK_TWO_FACTOR_REQUIRED=off` in `.env` and restart until Duo is back.

The app secrets are sealed with `HELPDESK_SECRET_KEY`: change that key and everyone's
two-factor has to be reset (and saved mail passwords entered again).
