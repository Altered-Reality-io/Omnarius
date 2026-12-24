# Omnarius agent for Linux

The Linux counterpart of the Windows agent in `../agent`. One Python file, standard library
only (Python 3.6+), run by systemd. It uses the same API and sends the same report, so Linux
machines show up on the Agents page and in Devices like Windows PCs: approval, Scan now,
Revoke, Revoke & block all work the same.

## Install

Copy this folder to the machine, then:

```sh
sudo ./install.sh --server https://omnarius.example.com --key <enrollment key>
journalctl -u omnarius-agent -f      # watch it enroll (within about 90 seconds)
```

The enrollment key is the one on Admin → Settings (Agents), the same one in the Windows
MSI. A new machine waits on the Agents page until an admin approves it. (Admin → Settings
can let a machine whose serial number matches a known device approve itself; that's off
unless you turn it on.)

- Update: copy the new folder over and run `sudo ./install.sh` (config and enrollment are kept).
- Remove: `sudo ./install.sh --uninstall`. The device stays in Omnarius until an admin
  deletes or revokes it.
- Private CA in front of the server: add `--ca /path/to/ca.pem` (it's copied to
  `/etc/omnarius-agent/ca.pem`). With `HELPDESK_TLS_MODE=internal` that's Caddy's own root:
  on the server, `docker compose cp proxy:/data/caddy/pki/authorities/local/root.crt ca.pem`.

## Try it without installing

```sh
sudo ./omnarius-agent.py collect     # prints the report it would send; sends nothing
```

Without sudo it still runs, but leaves out the SMBIOS UUID and serial number (root-only files).

## What it reports

| Section | Source |
|---|---|
| Identity | `/sys/class/dmi/id` (SMBIOS UUID, serial, vendor, model); device tree on ARM; `/etc/machine-id` only where there is no DMI at all |
| OS | `/etc/os-release`, kernel release, boot time, install date (root filesystem birth time), logged-in users (`who`) |
| Hardware | CPU (`/proc/cpuinfo`), installed RAM (online memory blocks), BIOS version and date, chassis type, virtualization |
| Disks | Local mounted filesystems, one row per device; the encryption column says `On (LUKS)` when dm-crypt is anywhere underneath |
| Network | `ip -j addr` / `ip -j route`; DNS servers from systemd-resolved or `resolv.conf` |
| Software | dpkg, rpm or pacman packages (vendor = the distribution), snaps, flatpaks. The newest install date is the Health panel's "Last patch" |
| Health | TPM, UEFI and Secure Boot, pending reboot (`/run/reboot-required`, `needs-restarting -r`, a replaced running kernel), battery wear |

Not collected yet: SMART / drive wear (needs `smartctl` and raw disk access).

## Security

- Outbound HTTPS only (plain http is refused except to this machine itself, for testing).
  It opens no ports, runs nothing the server sends and never updates itself.
- Runs as root only so it can read the SMBIOS UUID and serial, but systemd takes every
  capability away and makes the filesystem read-only apart from `/var/lib/omnarius-agent`
  (see `omnarius-agent.service`).
- `/etc/omnarius-agent/agent.conf` (enrollment key) and `/var/lib/omnarius-agent/state.json`
  (the agent's token) are root-only. If the server revokes the token, the agent drops it and
  enrolls again, which then needs an admin's approval; a blocked machine is refused and backs
  off to one try every 6 hours.
