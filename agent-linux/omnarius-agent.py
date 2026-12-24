#!/usr/bin/env python3
"""Omnarius inventory agent for Linux.

The Linux counterpart of the Windows agent (helpdesk/agent): it enrolls with the
shared enrollment key, checks in every few minutes and sends a full inventory report
once a day, or when a tech clicks "Scan now". Same API (/api/agent/v1/), same report
shape (helpdesk/agents/ingest.py), so the server treats both alike.

Everything it does is outbound HTTPS to the server. It opens no ports, runs no
commands it is sent and never updates itself. Standard library only, Python 3.6+.

    omnarius-agent run        the service loop (systemd runs this)
    omnarius-agent once       one check-in now, with the log on the terminal
    omnarius-agent collect    print the report it would send; sends nothing
"""

import glob
import gzip
import json
import os
import platform
import random
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone

VERSION = "0.1.2"
AGENT_VERSION = VERSION + "-linux"  # what the Agents page shows
CONFIG_PATH = "/etc/omnarius-agent/agent.conf"
STATE_DIR = "/var/lib/omnarius-agent"
STATE_PATH = os.path.join(STATE_DIR, "state.json")
DMI = "/sys/class/dmi/id/"
COMMAND_TIMEOUT = 60

# Placeholder values firmware vendors leave in DMI fields.
JUNK = {"", "none", "not specified", "not applicable", "to be filled by o.e.m.", "default string",
        "system serial number", "system product name", "system manufacturer", "o.e.m.", "oem",
        "0", "00000000", "0123456789", "123456789", "chassis serial number", "no asset tag", "unknown"}


def log(level, message):
    # systemd puts stderr in the journal with its own timestamps; stdout stays clean for `collect`.
    print(f"{level}: {message}", file=sys.stderr, flush=True)


# --- config and state ---------------------------------------------------------

def read_config(path):
    """KEY=VALUE lines; # starts a comment. Unknown keys are ignored."""
    config = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            config[key.strip().lower()] = value.strip().strip('"').strip("'")
    return config


def read_state():
    try:
        with open(STATE_PATH) as f:
            state = json.load(f)
            return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(state):
    """Atomic, and readable by root only: the token is the agent's credential."""
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    temp = STATE_PATH + ".tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(temp, STATE_PATH)


# --- small readers --------------------------------------------------------------

def read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read().strip().replace("\x00", "")
    except OSError:
        return None


def clean(value):
    if value is None:
        return None
    value = value.strip()
    return None if value.lower() in JUNK else value


def run(*args):
    """A command's stdout, or None if it isn't installed or fails."""
    if not shutil.which(args[0]):
        return None
    try:
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=COMMAND_TIMEOUT, universal_newlines=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).astimezone().isoformat(timespec="seconds")


def os_release():
    info = {}
    for path in ("/etc/os-release", "/usr/lib/os-release"):
        text = read(path)
        if text:
            for line in text.splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    info[key] = value.strip().strip('"')
            break
    return info


# --- identity -------------------------------------------------------------------

def machine_uuid():
    """The SMBIOS UUID, as Windows reports it, so a dual-boot or reinstalled PC is the
    same device. Boards without DMI (Raspberry Pi, other ARM) use /etc/machine-id."""
    if os.path.exists(DMI + "product_uuid") and not os.access(DMI + "product_uuid", os.R_OK):
        return None  # root-only; falling back to machine-id here would enroll a different identity
    uuid = clean(read(DMI + "product_uuid"))
    if uuid and set(uuid.replace("-", "")) - {"0", "f", "F"}:
        return uuid.upper()
    machine_id = read("/etc/machine-id") or read("/var/lib/dbus/machine-id")
    if machine_id and len(machine_id) == 32:
        m = machine_id.upper()
        return f"{m[:8]}-{m[8:12]}-{m[12:16]}-{m[16:20]}-{m[20:]}"
    return None


def identity():
    devicetree = "/sys/firmware/devicetree/base/"
    return {
        "smbios_uuid": machine_uuid(),
        "serial_number": clean(read(DMI + "product_serial")) or clean(read(DMI + "chassis_serial"))
        or clean(read(devicetree + "serial-number")),
        "hostname": socket.gethostname().split(".")[0],
        "manufacturer": clean(read(DMI + "sys_vendor")),
        "model": clean(read(DMI + "product_name")) or clean(read(devicetree + "model")),
    }


# --- the report -----------------------------------------------------------------

class Collector:
    def __init__(self):
        self.computer = {}
        self.facts = {}
        self.errors = []
        self.release = os_release()

    def section(self, name, collect):
        try:
            collect()
        except Exception as exc:  # one broken section must not lose the rest
            self.errors.append(f"{name}: {type(exc).__name__}: {exc}")
            log("WARN", f"collecting {name} failed: {exc}")

    def collect(self):
        snapshot = {}
        self.section("computer", self.hardware)
        self.section("os", self.operating_system)
        self.section("disks", lambda: snapshot.__setitem__("disks", self.disks()))
        self.section("adapters", lambda: snapshot.__setitem__("adapters", self.adapters()))
        self.section("software", lambda: snapshot.__setitem__("software", self.software()))
        self.section("security", self.security)
        self.section("pending_reboot", self.pending_reboot)
        self.section("battery", self.battery)
        self.facts["agent"] = "omnarius-agent " + AGENT_VERSION
        self.facts["collected_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        self.facts["collector_errors"] = self.errors
        snapshot["computer"] = {k: v for k, v in self.computer.items() if v not in (None, "")}
        snapshot["facts"] = self.facts
        return snapshot

    # hardware and OS

    def hardware(self):
        self.computer.update(identity())
        self.computer["bios_version"] = clean(read(DMI + "bios_version"))
        bios_date = clean(read(DMI + "bios_date"))  # MM/DD/YYYY
        if bios_date and re.match(r"^\d\d/\d\d/\d{4}$", bios_date):
            month, day, year = bios_date.split("/")
            self.computer["bios_date"] = f"{year}-{month}-{day}"
        self.computer["memory_mb"] = self.memory_mb()

        cpuinfo = read("/proc/cpuinfo") or ""
        names = re.findall(r"^model name\s*:\s*(.+)$", cpuinfo, re.M)
        sockets = set(re.findall(r"^physical id\s*:\s*(\d+)$", cpuinfo, re.M))
        cores = set()
        physical = None
        for line in cpuinfo.splitlines():
            if line.startswith("physical id"):
                physical = line.split(":")[1].strip()
            elif line.startswith("core id"):
                cores.add((physical, line.split(":")[1].strip()))
        name = names[0].strip() if names else None
        if not name:
            lscpu = run("lscpu") or ""
            found = re.search(r"^Model name:\s*(.+)$", lscpu, re.M)
            name = found.group(1).strip() if found else platform.processor() or None
        self.computer["cpu"] = re.sub(r"\s+", " ", name) if name else None
        self.computer["cpu_count"] = len(sockets) or 1
        self.facts["cpu_cores"] = len(cores) or os.cpu_count()
        self.facts["cpu_threads"] = os.cpu_count()

        chassis = (read(DMI + "chassis_type") or "").strip()
        self.facts["chassis"] = chassis_name(int(chassis)) if chassis.isdigit() else "unknown"
        asset = clean(read(DMI + "chassis_asset_tag"))
        if asset:
            self.facts["smbios_asset_tag"] = asset
        virt = (run("systemd-detect-virt") or "none").strip()
        self.facts["virtual"] = virt not in ("", "none")
        if self.facts["virtual"]:
            self.facts["virtualization"] = virt

    @staticmethod
    def memory_mb():
        """Installed RAM where the kernel shows it (online memory blocks), like Windows'
        sum of the sticks; otherwise MemTotal, which is a little less."""
        block = read("/sys/devices/system/memory/block_size_bytes")
        if block:
            online = 0
            for state in glob.glob("/sys/devices/system/memory/memory*/online"):
                online += read(state) == "1"
            if online:
                return int(block, 16) * online // (1024 * 1024)
        found = re.search(r"^MemTotal:\s*(\d+) kB", read("/proc/meminfo") or "", re.M)
        return int(found.group(1)) // 1024 if found else None

    def operating_system(self):
        r = self.release
        self.computer["os_name"] = r.get("PRETTY_NAME") or r.get("NAME") or "Linux"
        self.computer["os_version"] = r.get("VERSION_ID") or r.get("BUILD_ID")
        self.computer["os_build"] = platform.release()  # the kernel, e.g. 6.12.48-1-amd64
        self.computer["os_architecture"] = platform.machine()
        birth = (run("stat", "-c", "%W", "/") or "").strip()
        if birth.isdigit() and int(birth) > 0:
            self.computer["os_install_date"] = iso(int(birth))
        uptime = read("/proc/uptime")
        if uptime:
            self.computer["last_boot_at"] = iso(time.time() - float(uptime.split()[0]))
        fqdn = socket.getfqdn()
        if "." in fqdn and not fqdn.endswith((".localdomain", ".local", ".lan")):
            self.computer["domain"] = fqdn.split(".", 1)[1]
        users = []
        for line in (run("who") or "").splitlines():
            user = line.split()[0] if line.split() else ""
            if user and user not in users:
                users.append(user)
        self.computer["current_user"] = ", ".join(users) or None
        self.facts["os_family"] = "linux"
        self.facts["os_id"] = r.get("ID")

    # disks

    def disks(self):
        """Mounted local filesystems, one row per device (btrfs subvolumes and bind mounts
        show the same device again). The encryption column is LUKS under the volume."""
        local = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "jfs", "reiserfs", "bcachefs",
                 "vfat", "exfat", "ntfs", "ntfs3", "fuseblk"}
        seen = {}
        for line in (read("/proc/mounts") or "").splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            source, mount, fstype = parts[0], parts[1].replace("\\040", " "), parts[2]
            if fstype not in local or mount.startswith(("/snap/", "/var/lib/docker", "/var/lib/containers", "/run/")):
                continue
            if fstype == "vfat" and mount.startswith(("/boot", "/efi")):
                continue  # the EFI system partition; Windows doesn't list it either
            if source in seen and len(seen[source][0]) <= len(mount):
                continue
            seen[source] = (mount, fstype)
        disks = []
        for source, (mount, fstype) in sorted(seen.items(), key=lambda item: item[1][0]):
            try:
                stats = os.statvfs(mount)
            except OSError:
                continue
            disks.append({
                "name": mount,
                "volume_name": source,
                "file_system": fstype,
                "size_bytes": stats.f_blocks * stats.f_frsize,
                "free_bytes": stats.f_bavail * stats.f_frsize,
                "bitlocker": encryption(source),
            })
        return disks

    # network

    def adapters(self):
        links = json.loads(run("ip", "-j", "addr", "show") or "[]")
        routes = json.loads(run("ip", "-j", "route", "show", "default") or "[]")
        gateways = {}
        for route in routes:
            if route.get("dev") and route.get("gateway"):
                gateways.setdefault(route["dev"], route["gateway"])
        dns = dns_servers()
        adapters = []
        primary = None
        for link in links:
            name = link.get("ifname") or ""
            if link.get("link_type") == "loopback" or name.startswith(("veth", "docker", "br-", "virbr", "cni", "flannel")):
                continue
            addresses = [a for a in link.get("addr_info") or [] if a.get("scope") != "link" and a.get("local")]
            if not addresses:
                continue
            gateway = gateways.get(name)
            ipv4 = [a["local"] for a in addresses if a.get("family") == "inet"]
            adapters.append({
                "name": name,
                "mac_address": (link.get("address") or "").upper() or None,
                "ip_addresses": ", ".join(a["local"] for a in addresses),
                "gateway": gateway,
                "dns_servers": ", ".join(dns) if gateway else None,
                "dhcp_enabled": any(a.get("dynamic") for a in addresses),
            })
            if gateway and ipv4 and primary is None:
                primary = (ipv4[0], adapters[-1]["mac_address"])
        if primary:
            self.computer["ip_address"], self.computer["mac_address"] = primary
        return adapters

    # software

    def software(self):
        """Packages from whichever manager the distribution has, plus snaps and flatpaks.
        The vendor of a distribution package is the distribution."""
        distro = self.release.get("NAME") or "Linux"
        items = []
        dpkg = run("dpkg-query", "-W", "-f", "${Package}\t${Version}\t${Architecture}\t${db:Status-Abbrev}\n")
        if dpkg:
            for line in dpkg.splitlines():
                name, version, arch, status = (line.split("\t") + ["", "", "", ""])[:4]
                if status.strip() != "ii":
                    continue
                listed = f"/var/lib/dpkg/info/{name}:{arch}.list"
                if not os.path.exists(listed):
                    listed = f"/var/lib/dpkg/info/{name}.list"
                try:
                    installed = date.fromtimestamp(os.stat(listed).st_mtime).isoformat()
                except OSError:
                    installed = None
                items.append({"name": name, "vendor": distro, "version": version, "install_date": installed})
        rpm = run("rpm", "-qa", "--qf", "%{NAME}\t%{VERSION}-%{RELEASE}\t%{VENDOR}\t%{INSTALLTIME}\n")
        if rpm and not dpkg:  # rpm can be installed on Debian too, with an empty database
            for line in rpm.splitlines():
                name, version, vendor, installed = (line.split("\t") + ["", "", "", ""])[:4]
                if name.startswith("gpg-pubkey"):
                    continue
                items.append({"name": name, "version": version,
                              "vendor": vendor if vendor and vendor != "(none)" else distro,
                              "install_date": date.fromtimestamp(int(installed)).isoformat()
                              if installed.isdigit() else None})
        if not dpkg and not rpm and os.path.isdir("/var/lib/pacman/local"):
            for desc in glob.glob("/var/lib/pacman/local/*/desc"):
                fields = dict(re.findall(r"%([A-Z]+)%\n(.*)", read(desc) or ""))
                if fields.get("NAME"):
                    installed = fields.get("INSTALLDATE", "")
                    items.append({"name": fields["NAME"], "version": fields.get("VERSION"), "vendor": distro,
                                  "install_date": date.fromtimestamp(int(installed)).isoformat()
                                  if installed.isdigit() else None})
        snaps = run("snap", "list") or ""
        for line in snaps.splitlines()[1:]:
            cols = line.split()
            if len(cols) >= 5:
                items.append({"name": cols[0], "version": cols[1], "vendor": cols[4].rstrip("*\u2713"),
                              "install_location": "snap"})
        flatpaks = run("flatpak", "list", "--app", "--columns=name,application,version,origin") or ""
        for line in flatpaks.splitlines():
            cols = line.split("\t")
            if len(cols) >= 3 and cols[0]:
                items.append({"name": cols[0], "version": cols[2] or None, "vendor": cols[3] if len(cols) > 3 else None,
                              "install_location": "flatpak " + cols[1]})
        dates = [i["install_date"] for i in items if i.get("install_date")]
        if dates:
            # The Health panel's "Last patch": the newest package install or upgrade.
            self.facts["last_patch_installed"] = max(dates)
        return items

    # security, reboot, battery

    def security(self):
        tpm = "/sys/class/tpm/tpm0"
        if os.path.isdir(tpm):
            major = read(tpm + "/tpm_version_major")
            self.facts["tpm"] = {"present": True, "version": f"{major}.0" if major else None}
        else:
            self.facts["tpm"] = {"present": False}
        uefi = os.path.isdir("/sys/firmware/efi")
        self.facts["firmware"] = "UEFI" if uefi else "BIOS"
        if uefi:
            sb = glob.glob("/sys/firmware/efi/efivars/SecureBoot-*")
            try:
                with open(sb[0], "rb") as f:
                    data = f.read()
                self.facts["secure_boot"] = len(data) >= 5 and data[4] == 1  # 4 bytes of attributes first
            except (IndexError, OSError):
                self.facts["secure_boot"] = None
        else:
            self.facts["secure_boot"] = False

    def pending_reboot(self):
        reasons = []
        if os.path.exists("/run/reboot-required") or os.path.exists("/var/run/reboot-required"):
            packages = read("/run/reboot-required.pkgs") or ""
            reasons.append("updates: " + ", ".join(sorted(set(packages.split()))) if packages else "updates")
        if shutil.which("needs-restarting"):
            try:
                result = subprocess.run(["needs-restarting", "-r"], stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, timeout=COMMAND_TIMEOUT)
                if result.returncode == 1:
                    reasons.append("updates (needs-restarting)")
            except (OSError, subprocess.SubprocessError):
                pass
        if kernel_replaced():
            reasons.append("kernel updated")
        self.facts["pending_reboot"] = bool(reasons)
        self.facts["pending_reboot_reasons"] = reasons

    def battery(self):
        for path in sorted(glob.glob("/sys/class/power_supply/BAT*")):
            design, full = read(path + "/energy_full_design"), read(path + "/energy_full")  # µWh
            if not (design and full):
                volts = read(path + "/voltage_min_design")  # µV, with charge in µAh
                cdesign, cfull = read(path + "/charge_full_design"), read(path + "/charge_full")
                if volts and cdesign and cfull:
                    design = str(int(cdesign) * int(volts) // 1000000)
                    full = str(int(cfull) * int(volts) // 1000000)
            if design and full and design.isdigit() and full.isdigit() and int(design) > 0:
                designed, charged = int(design) // 1000, int(full) // 1000  # mWh
                self.facts["battery"] = {"designed_mwh": designed, "full_charge_mwh": charged,
                                         "health_percent": round(100 * charged / designed)}
                return


def kernel_replaced():
    """Arch and others delete the running kernel's modules when a new kernel is installed.
    Only said when the modules folder can be listed: the service's ProtectKernelModules
    hides it, and an unreadable folder must not read as "kernel updated"."""
    for base in ("/usr/lib/modules", "/lib/modules"):
        try:
            installed = os.listdir(base)
        except OSError:
            continue
        if installed:
            return platform.release() not in installed
    return False


def chassis_name(kind):
    if kind in (8, 9, 10, 14, 31):
        return "laptop"
    if kind in (30, 32):
        return "tablet"
    if kind in (3, 4, 5, 6, 7, 13, 15, 16, 35, 36):
        return "desktop"
    if kind in (17, 23, 28):
        return "server"
    return "other" if kind in (1, 2) else "unknown"


def encryption(source):
    """'On (LUKS)' if the volume sits on dm-crypt anywhere below it (LVM on LUKS too),
    'Off' for a plain block device, None when it can't tell (ZFS datasets, network)."""
    if not source.startswith("/dev/"):
        return None
    # Resolved through /sys, not /dev: the service runs with a private /dev (PrivateDevices).
    name = os.path.basename(source)
    if source.startswith("/dev/mapper/"):
        name = next((path.split("/")[4] for path in glob.glob("/sys/class/block/dm-*/dm/name")
                     if read(path) == name), name)
    elif not os.path.exists(f"/sys/class/block/{name}"):
        name = os.path.basename(os.path.realpath(source))

    def crypted(block, depth=0):
        if depth > 8:
            return False
        if (read(f"/sys/class/block/{block}/dm/uuid") or "").startswith("CRYPT-"):
            return True
        return any(crypted(os.path.basename(s), depth + 1) for s in glob.glob(f"/sys/class/block/{block}/slaves/*"))

    if not os.path.exists(f"/sys/class/block/{name}"):
        return None
    return "On (LUKS)" if crypted(name) else "Off"


def dns_servers():
    """The real upstream servers: systemd-resolved's stub (127.0.0.53) says nothing useful."""
    for path in ("/run/systemd/resolve/resolv.conf", "/etc/resolv.conf"):
        servers = re.findall(r"^nameserver\s+(\S+)", read(path) or "", re.M)
        servers = [s for s in servers if not s.startswith("127.")]
        if servers:
            return servers
    return []


# --- talking to the server ----------------------------------------------------

class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(f"HTTP {status}: {message}" if status else message)
        self.status = status


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect. urllib would, keeping the Authorization header, even from
    https to plain http on another host: the token and BitLocker escrow would go with it.
    The 3xx then surfaces as an HTTPError, like the Windows agent (AllowAutoRedirect = false)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Api:
    def __init__(self, config):
        self.base = config["server_url"].rstrip("/") + "/api/agent/v1/"
        self.context = ssl.create_default_context(cafile=config.get("ca_file") or None)
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=self.context), NoRedirects())

    def post(self, path, body, token=None, compress=False):
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", "User-Agent": "omnarius-agent/" + AGENT_VERSION}
        if compress:
            data = gzip.compress(data)
            headers["Content-Encoding"] = "gzip"
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method="POST")
        try:
            with self.opener.open(request, timeout=120) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                exc.close()
                raise ApiError(exc.code, "redirect to {} refused".format(exc.headers.get("Location") or "?"))
            try:
                detail = json.loads(exc.read() or b"{}").get("error") or exc.reason
            except ValueError:
                detail = exc.reason
            raise ApiError(exc.code, detail)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ApiError(None, str(getattr(exc, "reason", exc)))


def valid_server(url):
    """https only, like the Windows agent; plain http only to this machine, for testing."""
    if url.startswith("https://"):
        return True
    return re.match(r"^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/|$)", url) is not None


class Agent:
    """The service loop: the same schedule and back-offs as the Windows agent."""

    def __init__(self, config):
        self.config = config
        self.api = Api(config)
        self.state = read_state()
        self.checkin_seconds = 300
        self.report_minutes = 1440
        self.next_enroll = 0.0
        self.enroll_failures = 0
        self.next_report = 0.0
        self.report_failures = 0

    def save(self):
        write_state(self.state)

    def cycle(self):
        token = self.state.get("token")
        if not token:
            if time.time() < self.next_enroll:
                return
            token = self.enroll()
            if token:
                self.report(token)  # so a tech sees real data when approving
            return
        try:
            answer = self.api.post("checkin", {"agent_version": AGENT_VERSION}, token)
        except ApiError as exc:
            if exc.status == 401:
                log("WARN", "server no longer accepts this agent's token (revoked or replaced); enrolling again")
                self.state.pop("token", None)
                self.save()
                return
            raise
        self.schedule(answer)
        due = answer.get("report_now") is True or \
            time.time() - self.state.get("last_report", 0) >= self.report_minutes * 60
        if due and time.time() >= self.next_report:
            self.report(token)

    def enroll(self):
        try:
            request = identity()
            if not request["smbios_uuid"]:
                raise ApiError(None, "no SMBIOS UUID or machine-id to identify this machine (run as root?)")
            request.update(enrollment_key=self.config.get("enrollment_key", ""), agent_version=AGENT_VERSION)
            answer = self.api.post("enroll", request)
            if not answer.get("token"):
                raise ApiError(None, "no token in the enrollment reply")
            self.state["token"] = answer["token"]
            self.save()
            self.enroll_failures = 0
            self.schedule(answer)
            log("INFO", f"enrolled; status {answer.get('status', '?')}")
            return answer["token"]
        except ApiError as exc:
            # 15 min, 30, 1 h ... capped at 6 h, so a rejected, blocked or misconfigured machine stays quiet.
            self.enroll_failures += 1
            wait = min(360, 15 * 2 ** min(self.enroll_failures - 1, 5))
            self.next_enroll = time.time() + wait * 60
            log("ERROR", f"enrollment failed, next try in {wait} min: {exc}")
            return None

    def report(self, token):
        started = time.time()
        snapshot = Collector().collect()
        try:
            answer = self.api.post("report", snapshot, token, compress=True)
        except ApiError as exc:
            if exc.status == 401:
                log("WARN", "report refused: token no longer valid")
                self.state.pop("token", None)
                self.save()
                return
            # 5 min, 10, 20 ... capped at 4 h.
            self.report_failures += 1
            wait = min(240, 5 * 2 ** min(self.report_failures - 1, 6))
            self.next_report = time.time() + wait * 60
            log("ERROR", f"report upload failed, next try in {wait} min: {exc}")
            return
        self.state["last_report"] = time.time()
        self.save()
        self.report_failures, self.next_report = 0, 0.0
        log("INFO", f"report sent in {int(time.time() - started)}s; status {answer.get('status', '?')}")

    def schedule(self, answer):
        seconds, minutes = answer.get("checkin_seconds"), answer.get("report_minutes")
        if isinstance(seconds, int) and seconds >= 60:
            self.checkin_seconds = seconds
        if isinstance(minutes, int) and minutes >= 15:
            self.report_minutes = minutes

    def forever(self):
        log("INFO", f"omnarius-agent {AGENT_VERSION} starting")
        time.sleep(random.randint(5, 90))  # spread the boot rush
        while True:
            try:
                self.cycle()
            except Exception as exc:
                log("ERROR", f"cycle failed: {exc}")
            time.sleep(self.checkin_seconds)


def main(argv):
    command = argv[1] if len(argv) > 1 else ""
    if command == "collect":
        if os.geteuid() != 0:
            log("NOTE", "not root: the hardware ID (SMBIOS UUID) and serial number are left out")
        json.dump(Collector().collect(), sys.stdout, indent=2)
        print()
        return 0
    if command in ("--version", "version"):
        print(AGENT_VERSION)
        return 0
    if command not in ("run", "once"):
        print(__doc__.strip().split("\n\n")[-1], file=sys.stderr)
        return 2
    try:
        config = read_config(os.environ.get("OMNARIUS_AGENT_CONFIG", CONFIG_PATH))
    except OSError as exc:
        log("ERROR", f"can't read the config: {exc}")
        return 1
    if not valid_server(config.get("server_url", "")):
        log("ERROR", "server_url must be an https:// address; nothing sent")
        return 1
    agent = Agent(config)
    if command == "once":
        if "--report" in argv:  # send a report now even if one went out today
            agent.state.pop("last_report", None)
        agent.cycle()
        return 0
    agent.forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
