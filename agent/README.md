# Helpdesk Agent

A small Windows service (.NET Framework 4.8, ~65 KB) that
reports a PC's inventory to the helpdesk. It runs on Windows 10/11, Server
2012 R2+ and Windows 7 (with .NET 4.8 installed).

What it does: once a day (or when a tech clicks **Scan now**) it collects
hardware, OS build, disks with BitLocker state, network adapters, installed
software, TPM, Secure Boot / UEFI, Defender and third-party antivirus status,
hotfixes / last patch date, pending reboot, monitors and battery health, and
POSTs it as JSON over HTTPS. It checks in every 5 minutes for a "Scan now".

Since 1.0.16 it also sends the last 30 days of **updates and restarts** for
the device page: Windows Update history (title, KB, installed / failed and
the error code, Defender definitions collapsed to the newest) and, from the
System event log, starts, shutdowns, requested restarts (who and why),
unexpected shutdowns, blue screens, sleep and wake. Structured fields only,
never event message text; capped at 60 updates and 80 events.

What it does not do: open ports, run commands, update itself, or trust a
server whose certificate does not validate. (The Spiceworks agent does all
of the risky ones.)

## Build (Linux)

    sudo pacman -S msitools          # once, for wixl
    agent/installer/build.sh <profile>       # omnarius, or path/to/yours.env; -> agent/dist/<exe>-<version>.msi      (64-bit Windows)
    agent/installer/build.sh <profile> x86   # -> agent/dist/<exe>-<version>-x86.msi  (32-bit Windows)

The x86 package is the same exe and the same identity, for the odd 32-bit PC
(Windows 7 SP1 works; it needs .NET Framework 4.8 installed and must trust
Let's Encrypt's root). It refuses to install on 64-bit Windows. On Windows 7
there's less to report: no BitLocker/TPM details unless the edition has them,
drive health from SMART only, no Defender status.

A **profile** sets who the agent is on the PC: exe and service name, product
name, the `<Org>` folder used below, and the MSI UpgradeCode. `omnarius`
(`agent/profiles/omnarius.env`) is the neutral build. For your own
organisation, copy it somewhere outside the repo, give it your names and new
GUIDs (`uuidgen`), and build with its path:
`agent/installer/build.sh ~/our-agent.env`. (`agent/profiles/*.env` other
than omnarius is git-ignored, so a copy left there isn't committed.) Once PCs run a profile,
never change it: a new service name, registry key or UpgradeCode installs a
second agent beside the first instead of upgrading it.

Bump `<Version>` in `HelpdeskAgent.csproj` for each release; the MSI upgrades
older versions of the same profile in place.

In the paths below, `<Org>` and `<exe>` are the profile's `AGENT_ORG_DIR` and
`AGENT_EXE`.

## Deploy

One step: install the MSI with the two settings as properties.

    msiexec /i <exe>-<version>.msi /qn SERVERURL=https://<helpdesk host> ENROLLMENTKEY=<key>

- `SERVERURL` = `https://<helpdesk host>` (no trailing path)
- `ENROLLMENTKEY` = the server's `HELPDESK_AGENT_ENROLLMENT_KEY`

Each is written to `HKLM\SOFTWARE\<Org>\HelpdeskAgent` only when given, and is
never removed by an upgrade or uninstall, so later versions can be pushed
without them. The key is hidden from msiexec logs.

- **ESET PROTECT:** a Software Install task with the MSI's URL (or a
  `file://\\server\share\...` path readable by Domain Computers) and the two
  properties in *Installation parameters*. Point it at a dynamic group of PCs
  without the agent (or with an older version) to catch new machines.
- **GPO:** Software installation can't pass properties, so set the values with
  a registry preference (Computer Configuration > Preferences > Windows
  Settings > Registry, REG_SZ) and assign the MSI from a share readable by
  Domain Computers.

Optional value, set by hand or registry preference: `CertSha256` = SHA-256
fingerprint of the server certificate, only if it is self-signed/internal (a
pinned Let's Encrypt cert breaks at every renewal).

Changing a setting on PCs that already have this version: `reg add` it (e.g. an
ESET Run Command task), or ship it with the next version. The enrollment key is
only used to enroll, so rotating it only matters for PCs not enrolled yet.

The agent locks that registry key to SYSTEM and Administrators on first start
and keeps its per-PC token DPAPI-encrypted in the `State` subkey.

New PCs show up under **Inventory > Agents** and wait for an admin to approve
them. For a rollout, Settings can approve automatically a PC whose serial (and
UUID) match an asset with no agent yet (e.g. imported from Spiceworks). Those
are what the agent reports, so anyone with the enrollment key could claim such
an asset while it's on: turn it off again afterwards. A re-enrollment of an
already-approved PC always waits for a click.

## Testing on one PC

    <exe>.exe --dump        # print the JSON it would send; sends nothing (run as Administrator)
    <exe>.exe --run-once    # one enroll / check-in / report pass, logs to the console

Log: `C:\ProgramData\<Org>\HelpdeskAgent\agent.log`.

BitLocker recovery passwords are sent by default, encrypted on the PC with the
vault's public key (the server can't read them; opening one needs the vault
passphrase and is logged). Set `CollectBitLockerKeys` = `0` to never send them.
Until a vault exists on the server, nothing is sent.
